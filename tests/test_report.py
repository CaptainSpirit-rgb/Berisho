"""The daily analytical report: market context, one card per stock, thesis checks,
raw data at the bottom, and the fallback to the classic digest when Claude can't run."""

import datetime as dt
import json
import os
import stat
import sys

import pytest
import scenario
from scenario import NOW, WATCH

from market_intel.collectors import calendar
from market_intel.delivery import report as report_render
from market_intel.delivery.digest import build_digest
from market_intel.research import market, packet, validate
from market_intel.research.select import select_tickers

SETTINGS = {
    "benchmark": {"symbol": "SPY", "regime_ma_days": 200},
    "sentiment": {"enabled": False},
    "research": {"max_tickers": 1},
}


@pytest.fixture
def db(con):
    scenario.build(con)
    scenario.load(con, "QQQ", [600.0] * 25 + [606.0])  # +1.0% today
    return con


# --------------------------------------------------------------------------- calendar
def test_next_earnings_date_shapes():
    today = dt.date(2026, 11, 20)
    cal = {"Earnings Date": [dt.date(2026, 11, 1), dt.date(2027, 1, 28), dt.date(2027, 1, 30)]}
    assert calendar.next_earnings_date(cal, today) == dt.date(2027, 1, 28)
    assert calendar.next_earnings_date({"Earnings Date": []}, today) is None
    assert calendar.next_earnings_date(None, today) is None


def test_collect_calendar_keeps_old_row_on_failure(db):
    def fetch(sym):
        if sym == "NVDA":
            raise RuntimeError("Yahoo down")
        return {"Earnings Date": [dt.date(2027, 1, 28)]}

    calendar.collect_calendar(db, ["AAPL"], fetch, NOW)
    out = calendar.collect_calendar(db, ["AAPL", "NVDA"], fetch, NOW)
    assert out == {"AAPL": dt.date(2027, 1, 28), "NVDA": None}
    up = calendar.upcoming(db, "AAPL", NOW.date())
    assert up["earnings_date"] == "2027-01-28" and up["days_away"] == 69
    assert calendar.upcoming(db, "NVDA", NOW.date()) is None


# ----------------------------------------------------------------------------- market
def test_market_context_and_move_vs_market(db):
    src = packet.Sources()
    d = build_digest(db, WATCH, SETTINGS, NOW)
    m = market.market_context(db, SETTINGS, d.as_of, d.regime, src)
    spy, qqq = m["indexes"]
    assert (spy["name"], spy["change_1d_pct"]) == ("S&P 500", -0.7)
    assert (qqq["name"], qqq["change_1d_pct"]) == ("Nasdaq 100", 1.0)
    assert m["regime"]["regime"] == "bear"
    assert {"prices:SPY", "prices:QQQ"} <= set(src.items)
    nvda = packet.price_stats(db, "NVDA", d.as_of)
    assert market.move_vs_market(nvda, m)["vs_index_1d_pts"] == -13.3
    assert nvda["pct_above_52w_low"] == 0.0  # today's close is the 52-week low
    line = report_render.market_line(m)
    assert "S&P 500 -0.7% today" in line and "Nasdaq 100 +1.0% today" in line
    assert "regime BEAR" in line


def test_report_covers_every_watchlist_stock(db):
    d = build_digest(db, WATCH, SETTINGS, NOW)
    picks = select_tickers(
        db, [s.symbol for s in WATCH], d.flags, [], NOW, max_tickers=1, cover_watchlist=True
    )
    assert [(p.symbol, p.depth) for p in picks] == [
        ("NVDA", "full"),
        ("AAPL", "light"),
        ("JPM", "light"),
    ]


# ----------------------------------------------------------------------- validate/render
def _final():
    return {
        "brief": {
            "changed": "NVDA fell 14.0% after results while the S&P 500 slipped 0.7%.",
            "matters": "The drop is stock-specific: the outlook says revenue will decline.",
            "attention": "Nothing needs action today.",
        },
        "market_context": {
            "text": "Bear market; Nasdaq 100 up 1.0% today.",
            "source_ids": ["prices:SPY", "prices:QQQ"],
        },
        "items": [
            {
                "ticker": "NVDA",
                "headline": "Fell after results",
                "move": {
                    "text": "Down 14.0% vs the market's 0.7% drop: stock-specific, after the 8-K",
                    "source_ids": ["prices:NVDA", "filing:0001045810-26-000088"],
                },
                "watch_next": [
                    {"text": "Earnings on 2027-02-25", "source_ids": ["calendar:NVDA"]},
                    {"text": "Invented level 99.9", "source_ids": ["prices:NVDA"]},
                ],
                "reasons": [
                    {
                        "text": "Outlook: revenue expected to decline",
                        "source_ids": ["filing:0001045810-26-000088"],
                    }
                ],
                "confidence": "low",
                "stance": None,
                "stance_withheld_reason": "Only one quarter of data.",
            },
            {
                "ticker": "AAPL",
                "headline": "Quiet day",
                "move": {"text": "Down 1.0% with the market", "source_ids": ["prices:AAPL"]},
                "confidence": "low",
                "stance": None,
            },
        ],
    }


@pytest.fixture
def run(db, tmp_path):
    db.execute("INSERT INTO earnings_calendar VALUES ('NVDA', '2027-02-25', '2026-11-20 10:00:00')")
    run_dir = tmp_path / "2026-11-20"
    m = packet.build_run(db, WATCH, [], SETTINGS, run_dir, now=NOW, cover_watchlist=True)
    (run_dir / "reports" / "final.json").write_text(json.dumps(_final()))
    return run_dir, m


def test_packets_carry_market_and_earnings(run):
    run_dir, m = run
    assert [t["symbol"] for t in m["tickers"]] == ["NVDA", "AAPL", "JPM"]
    assert m["market"]["indexes"][1]["symbol"] == "QQQ"
    nvda = json.loads((run_dir / "packets" / "NVDA.json").read_text())
    assert nvda["upcoming"]["next_earnings"]["earnings_date"] == "2027-02-25"
    assert nvda["quant"]["vs_market"]["vs_index_1d_pts"] == -13.3
    assert "prices:QQQ" in nvda["sources"]


def test_light_cards_expect_no_specialist_reports(run):
    run_dir, m = run
    assert [t["reports"] == {} for t in m["tickers"]] == [False, True, True]
    _, validation = validate.validate_run(run_dir)
    missing = [i for i in validation["issues"] if i["problem"] == "report missing"]
    assert {i["where"].split("/")[1] for i in missing} == {"NVDA"}


def test_no_llm_is_not_a_failure(tmp_path, monkeypatch, capsys):
    cli, path = _cli_env(tmp_path, monkeypatch, None)
    rc = cli.main(["report", "--dry-run", "--no-llm", "--no-fetch", "--db", str(path)])
    assert rc == 0 and "MARKET DIGEST" in capsys.readouterr().out


def test_validator_checks_the_new_fields(run):
    run_dir, _ = run
    final, validation = validate.validate_run(run_dir)
    assert final["brief"]["attention"] == "Nothing needs action today."
    assert final["market_context"]["source_ids"] == ["prices:SPY", "prices:QQQ"]
    nvda = final["items"][0]
    assert nvda["move"]["text"].startswith("Down 14.0%")
    assert [c["text"] for c in nvda["watch_next"]] == ["Earnings on 2027-02-25"]
    problems = " | ".join(i["problem"] for i in validation["issues"])
    assert "99.9" in problems
    # AAPL moved -1.0%, which is in its packet; the number checks pass.
    assert final["items"][1]["move"] is not None


def test_render_report_order_and_raw_data(run, db):
    run_dir, m = run
    final, _ = validate.validate_run(run_dir)
    d = build_digest(db, WATCH, SETTINGS, NOW)
    text = report_render.render(final, m, d, as_html=False)
    order = [
        text.index("In brief"),
        text.index("🌍 Market"),
        text.index("Stock by stock"),
        text.index("NVDA · INSUFFICIENT EVIDENCE"),
        text.index("Also in the data"),
        text.index("**Links**"),
    ]
    assert order == sorted(order)
    assert "**What changed:** NVDA fell 14.0%" in text
    assert "125.50 -14.0% today, -23.0% 5d (market -0.7%) · volume 2.4x usual" in text
    assert "**Move:** Down 14.0%" in text and "\n\n**Watch next:**" in text
    assert "after the 8-K ([NVDA 8-K, 17 Nov])" in text
    assert f"[NVDA 8-K, 17 Nov]: {scenario.NVDA_8K}" in text
    # The body has no bare addresses, no numbers table and no filing it already linked to.
    body = text[: text.index("**Links**")]
    assert "http" not in body and "NUMBERS" not in body
    other = body[body.index("Also in the data") :]
    assert "JPM 8-K" in other and "NVDA 8-K" not in other
    assert "you decide" in text
    html = report_render.render(final, m, d, as_html=True)
    assert "<b>📎 Also in the data</b>" in html and "<i>Fell after results</i>" in html
    assert "<blockquote expandable><b>Other filings</b>" in html and "[1]" not in html
    assert f'<a href="{scenario.NVDA_8K}">NVDA 8-K, 17 Nov</a>' in html
    full = report_render.render(final, m, d, as_html=False, raw_data="full")
    assert "RAW DATA" in full and "NUMBERS" in full and "Also in the data" not in full
    no_raw = report_render.render(final, m, d, as_html=False, raw_data="off")
    assert "RAW DATA" not in no_raw and "Also in the data" not in no_raw


def test_render_holdings_thesis_section(run, db):
    run_dir, m = run
    final, _ = validate.validate_run(run_dir)
    final["items"][1]["held"] = True
    final["items"][1]["thesis_check"] = {
        "thesis": "iPhone 18 lifts it",
        "status": "weakening",
        "evidence": [{"text": "Down 3.8% in 5 days", "source_ids": ["prices:AAPL"]}],
    }
    m = dict(m)
    m["portfolio"] = {
        "positions": [
            {
                "symbol": "AAPL",
                "value_usd": 2.03,
                "invested_usd": 2.0,
                "last_close": 342.5,
                "return_pct": 1.5,
                "buy_date": "2026-09-30",
                "benchmark_return_pct": -5.5,
                "thesis": "x",
            }
        ]
    }
    d = build_digest(db, WATCH, SETTINGS, NOW)
    text = report_render.render(final, m, d, as_html=False)
    assert "Your holdings: thesis check" in text
    assert (
        '"iPhone 18 lifts it" → WEAKENING' in text
        and "🟡 **AAPL** $342.50/share · your $2.00 → $2.03" in text
    )


# ------------------------------------------------------------------------------ CLI
def _cli_env(tmp_path, monkeypatch, final):
    from market_intel import cli, config
    from market_intel.storage import db as dbmod

    path = tmp_path / "data" / "test.duckdb"
    c = dbmod.connect(path)
    dbmod.init_schema(c)
    scenario.build(c)
    c.close()
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    body = (
        f"cat > \"$dir/reports/final.json\" <<'JSON'\n{json.dumps(final)}\nJSON\n"
        'echo \'{"is_error": false, "num_turns": 3}\'\n'
        if final
        else 'echo \'{"is_error": true, "result": "usage limit reached"}\'; exit 1\n'
    )
    fake.write_text(
        "#!/bin/sh\ndir=$(echo \"$2\" | sed -n 's/.*run directory \\(.*\\)\\.$/\\1/p')\n" + body
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("MARKET_INTEL_NO_AGENTS")
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(config, "load_watchlist", lambda path=None: list(WATCH))
    monkeypatch.setattr(config, "load_settings", lambda path=None: dict(SETTINGS))
    return cli, path


@pytest.mark.skipif(sys.platform == "win32", reason="fake CLI is a shell script")
def test_report_command_dry_run(tmp_path, monkeypatch, capsys):
    cli, path = _cli_env(tmp_path, monkeypatch, _final())
    rc = cli.main(["report", "--dry-run", "--no-fetch", "--db", str(path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "Daily report" in out and "What matters:" in out and "Also in the data" in out


@pytest.mark.skipif(sys.platform == "win32", reason="fake CLI is a shell script")
def test_report_falls_back_to_digest(tmp_path, monkeypatch, capsys):
    cli, path = _cli_env(tmp_path, monkeypatch, None)
    rc = cli.main(["report", "--dry-run", "--no-fetch", "--db", str(path)])
    out = capsys.readouterr().out
    assert rc == 1, out  # digest still printed, but the failed Claude run shows in the exit code
    assert "MARKET DIGEST" in out
    assert "analytical report couldn't be written today" in out and "usage limit" in out
