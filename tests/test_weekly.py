"""The Sunday deep dive: weekly packet, stance scorecard, validator and rendering."""

import datetime as dt
import json

import pytest
import scenario
from scenario import WATCH

from market_intel.delivery import weekly_report
from market_intel.research import weekly
from market_intel.research.portfolio import Position

SETTINGS = {
    "benchmark": {"symbol": "SPY", "regime_ma_days": 200},
    "sentiment": {"enabled": False},
}
SUNDAY = dt.datetime(2026, 11, 22, 8, 0, tzinfo=dt.UTC)


@pytest.fixture
def db(con):
    scenario.build(con)
    scenario.load(con, "QQQ", [600.0] * 25 + [606.0])
    # Two stances made on 6 Nov (closes then: AAPL 356, NVDA 163; SPY 730) and one today.
    con.execute(
        "INSERT INTO stances (run_date, ticker, held, stance, confidence, close_at_stance, "
        "benchmark_close) VALUES ('2026-11-06', 'AAPL', true, 'hold', 'medium', 356, 730), "
        "('2026-11-06', 'NVDA', false, 'avoid', 'medium', 163, 730), "
        "('2026-11-19', 'JPM', false, 'watch', 'medium', 310.5, 690)"
    )
    con.execute(
        "INSERT INTO agent_reports (run_date, agent, ticker, report) VALUES "
        "('2026-11-18', 'cio', 'NVDA', ?), ('2026-11-19', 'cio', 'NVDA', ?)",
        [
            json.dumps({"headline": "Results day", "stance": None}),
            json.dumps({"headline": "Fell after results", "move": {"text": "Down 14.0%"}}),
        ],
    )
    return con


def test_verdict_rules():
    assert weekly.verdict("hold", 2.0, 30) == "right"
    assert weekly.verdict("avoid", 2.0, 30) == "wrong"
    assert weekly.verdict("trim", -1.0, 30) == "right"
    assert weekly.verdict("hold", 2.0, 3) == "too_early"
    assert weekly.verdict("watch", 2.0, 30) == "neutral"
    assert weekly.verdict("hold", None, 30) == "no_price"


def test_scorecard(db):
    s = weekly.scorecard(db, dt.date(2026, 11, 19), 120, "SPY")
    calls = {c["ticker"]: c for c in s["calls"]}
    # AAPL 356 -> 342.5 = -3.8%; SPY 730 -> 690 = -5.5%; excess +1.7: hold was right.
    assert calls["AAPL"]["return_pct"] == -3.8 and calls["AAPL"]["excess_pts"] == 1.7
    assert calls["AAPL"]["verdict"] == "right"
    # NVDA 163 -> 125.5 = -23.0%, excess -17.5: avoid was right.
    assert calls["NVDA"]["verdict"] == "right"
    assert calls["JPM"]["verdict"] == "too_early"
    by = {r["stance"]: r for r in s["by_stance"]}
    assert by["hold"] == {
        "stance": "hold",
        "calls": 1,
        "scored": 1,
        "right": 1,
        "avg_excess_pts": 1.7,
    }


@pytest.fixture
def run(db, tmp_path):
    run_dir = tmp_path / "weekly-2026-11-22"
    pos = [Position("AAPL", 2.0, dt.date(2026, 10, 23), "gift", "iPhone 18 lifts it")]
    packet = weekly.build_weekly_run(db, WATCH, pos, SETTINGS, run_dir, now=SUNDAY)
    report = {
        "summary": "Bear market week: the S&P 500 fell 3.1% over 5 days.",
        "market_week": {"text": "S&P 500 -3.1% over 5 days", "source_ids": ["prices:SPY"]},
        "trends": [
            {"text": "NVDA fell 23.0% in 5 days", "source_ids": ["prices:NVDA", "research:NVDA"]},
            {"text": "Made-up 42.4% rally", "source_ids": ["prices:JPM"]},
        ],
        "holdings": [
            {
                "ticker": "AAPL",
                "thesis": "iPhone 18 lifts it",
                "status": "weakening",
                "text": "Down 3.8% in 5 days",
                "source_ids": ["prices:AAPL"],
            },
            {"ticker": "NVDA", "status": "intact", "text": "x", "source_ids": ["prices:NVDA"]},
        ],
        "calls_review": [{"text": "Too few calls to judge", "source_ids": ["scorecard"]}],
        "candidates": [],
        "next_week": [
            {"text": "Allocate 10% of the portfolio to JPM", "source_ids": ["prices:JPM"]}
        ],
    }
    (run_dir / "reports" / "weekly.json").write_text(json.dumps(report))
    return run_dir, packet


def test_weekly_packet(run):
    _, packet = run
    assert packet["week_ending"] == "2026-11-19"
    stocks = {s["ticker"]: s for s in packet["stocks"]}
    assert stocks["AAPL"]["held"] and not stocks["NVDA"]["held"]
    assert [v["headline"] for v in stocks["NVDA"]["week_views"]] == [
        "Results day",
        "Fell after results",
    ]
    assert "research:NVDA" in packet["sources"] and "scorecard" in packet["sources"]
    assert packet["market"]["indexes"][1]["symbol"] == "QQQ"


def test_weekly_validator(run):
    run_dir, _ = run
    report, validation = weekly.validate_weekly(run_dir)
    assert [c["text"] for c in report["trends"]] == ["NVDA fell 23.0% in 5 days"]
    assert [h["ticker"] for h in report["holdings"]] == ["AAPL"]
    assert report["next_week"] == []  # sizing language removed
    problems = " | ".join(i["problem"] for i in validation["issues"])
    assert "42.4%" in problems and "not one of Luka's holdings" in problems
    assert validation["summary"]["publishable"]


def test_weekly_render(run):
    run_dir, packet = run
    report, _ = weekly.validate_weekly(run_dir)
    text = weekly_report.render(packet, report, as_html=False)
    assert "Weekly deep dive · week to 19 Nov 2026" in text
    assert '🟡 AAPL "iPhone 18 lifts it" → WEAKENING' in text
    assert "AAPL*" in text and "hold: 1 call(s), 1 of 1 right, avg +1.7 pts" in text
    assert "NVDA fell 23.0% in 5 days [" in text and "Sources:" in text
    html = weekly_report.render(packet, report, as_html=True)
    assert "<pre>" in html and "<b>🔭 Trends this week</b>" in html
    bare = weekly_report.render(packet, None, as_html=False, reason="usage limit")
    assert "isn't available (usage limit); numbers only" in bare
    assert "How past calls did" in bare


def test_weekly_report_cli_no_llm(tmp_path, monkeypatch, capsys):
    from market_intel import cli, config
    from market_intel.storage import db as dbmod

    path = tmp_path / "data" / "t.duckdb"
    c = dbmod.connect(path)
    dbmod.init_schema(c)
    scenario.build(c)
    c.close()
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(config, "load_watchlist", lambda path=None: list(WATCH))
    monkeypatch.setattr(config, "load_settings", lambda path=None: dict(SETTINGS))
    rc = cli.main(["weekly-report", "--dry-run", "--no-llm", "--db", str(path)])
    out = capsys.readouterr().out
    assert rc == 0 and "Weekly deep dive" in out and "numbers only" in out
