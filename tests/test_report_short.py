"""The short Telegram report, its attached full version, and wording mistakes from the
report of 22 Dec 2026."""

import json

import pytest
import scenario
from scenario import NOW, WATCH

from market_intel import cli
from market_intel.collectors import filing_text
from market_intel.delivery import report as report_render
from market_intel.delivery import telegram
from market_intel.delivery.digest import build_digest
from market_intel.research import packet, validate

SETTINGS = {
    "benchmark": {"symbol": "SPY", "regime_ma_days": 200},
    "sentiment": {"enabled": False},
    "research": {"max_tickers": 1},
}


# ------------------------------------------------------------------------- wording
@pytest.mark.parametrize(
    ("text", "plain"),
    [
        (
            "Revenue growth decelerated from +27.7% to +8.1% (quarter-over-quarter, -19.6 pts)",
            "Revenue growth decelerated from +27.7% to +8.1% (yearly growth, latest quarter vs "
            "the one before, -19.6 pts)",
        ),
        ("Data center sales rose 22% quarter-over-quarter",) * 2,  # a filing may well say so
        (
            "costs are rising; source unidentified in the packet",
            "costs are rising; source unidentified in the data",
        ),
        (
            "No segment breakdown in the XBRL fundamentals packet",
            "No segment breakdown in the data",
        ),
        ("No trades (source_id: null) in the window", "No trades in the window"),
        (
            "mean -0.02 vs usual -0.16, z +0.6, volume 1.7x",
            "mean -0.02 vs usual -0.16, volume 1.7x",
        ),
        ("Pricing was up in the third quarter",) * 2,
    ],
)
def test_working_terms_are_put_in_plain_words(text, plain):
    assert validate.plain_words(text) == plain


def _ctx(**kw):
    return validate.Context(
        {
            "portfolio:KO": {"type": "portfolio"},
            "xbrl:KO": {"type": "financials"},
        },
        [],
        **kw,
    )


@pytest.mark.parametrize(
    ("ids", "margin", "growth", "ok"),
    [
        (["portfolio:KO"], 1.0, 1.0, False),  # only the price went up
        (["portfolio:KO", "xbrl:KO"], -0.7, 0.7, False),  # KO on 22 Dec
        (["xbrl:KO"], 1.0, -4.6, False),
        (["xbrl:KO"], -0.3, 0.7, True),
        (["xbrl:KO"], None, None, True),
    ],
)
def test_strengthening_needs_an_improving_business(ids, margin, growth, ok):
    f = {"operating_margin_change_pts": margin, "growth_acceleration_pts": growth}
    rules = {"strengthening_max_decline_pts": 0.5}
    why = validate._not_strengthening([{"source_ids": ids}], _ctx(fundamentals=f), rules)
    assert (why is None) is ok


def test_gaps_the_data_can_settle_are_not_left_to_the_agent():
    raw = [
        "8-K text for Dec 15 (item 8.01) and Dec 7 officer change not read",
        "No insider trades in the window: no Form 4 data collected",
        "No Azure segment revenue breakdown",
        "No 8-K confirming the Nordic bottling realignment",
    ]
    ctx = _ctx(insiders={"sellers": 0}, unread_filings=["8-K of 2026-10-20"])
    assert validate._missing_data(raw, ctx, validate.Result(), "x") == [
        *raw[2:],
        "Text not collected for: 8-K of 2026-10-20",
    ]


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("5 insiders sold $25.6M since 22 Sep; 4 acted outside a 10b5-1 plan", True),
        ("Five insiders sold $25.6M outside any 10b5-1 plan", False),
        ("6 insiders sold; 4 acted outside a 10b5-1 plan", False),
    ],
)
def test_everyone_and_those_outside_a_plan_are_counted_apart(text, ok):
    plans = [{"under_10b5_1_plan": p} for p in ("all", "none", "none", "none", "none")]
    ins = {"sellers": 5, "open_market_buyers": 0, "sellers_detail": plans}
    assert (validate.insider_count_problem(text, ins)[0] is None) is ok


# ------------------------------------------------------------------ filings and insiders
def test_filing_text_is_fetched_as_far_back_as_the_packets_go(con, monkeypatch):
    since = {}
    monkeypatch.setattr(cli.config, "load_env", lambda: None)
    monkeypatch.setattr(cli.config, "load_watchlist", lambda path=None: WATCH)
    monkeypatch.setenv("SEC_USER_AGENT", "Test test@example.com")
    monkeypatch.setattr("market_intel.collectors.edgar.collect_filings", lambda *a, **k: [])

    def collect(con, client, symbols, start):
        since["days"] = (cli_now() - start).days
        return 0, []

    import datetime as dt

    def cli_now():
        return dt.datetime.now(dt.UTC).replace(tzinfo=None)

    monkeypatch.setattr(filing_text, "collect_filing_text", collect)
    assert cli._collect_filings(con, {"digest": {"filings_days": 7}})
    assert since["days"] == 120


def test_no_insider_trades_is_stated_as_checked(con):
    ins = packet._insiders(con, "JPM", NOW.date(), packet.Sources())
    assert ins["status"].startswith("checked: no insider")


# ------------------------------------------------------------------------- telegram
def test_length_is_what_telegram_counts():
    link = '<a href="https://www.sec.gov/' + "x" * 300 + '">KO 10-Q</a>'
    assert telegram.visible_length(link + " &amp; 📊") == len("KO 10-Q & ") + 2
    assert len(telegram.split_html("\n\n".join([link] * 20))) == 1


def test_split_keeps_formatting_and_size_under_the_limits():
    msgs = telegram.split_html("\n\n".join(["<b>a</b> " * 10] * 20))
    assert len(msgs) == 3
    assert all(m.count("<b>") <= telegram.MAX_ENTITIES for m in msgs)


def test_send_document_uploads_the_file():
    calls = []

    class Session:
        def post(self, url, timeout=None, **kw):
            calls.append((url, kw))
            return type("R", (), {"status_code": 200, "json": lambda self: {"ok": True}})()

    c = telegram.TelegramClient(telegram.TelegramConfig("1:T", "42"), session=Session())
    c.send_document("r.html", b"<p>", "The full report")
    [(url, kw)] = calls
    assert url.endswith("/sendDocument") and "json" not in kw
    assert kw["data"]["chat_id"] == "42" and kw["files"]["document"][:2] == ("r.html", b"<p>")


# --------------------------------------------------------------------------- layout
@pytest.fixture
def report(con, tmp_path):
    scenario.build(con)
    run_dir = tmp_path / "2026-11-20"
    m = packet.build_run(con, WATCH, [], SETTINGS, run_dir, now=NOW, cover_watchlist=True)
    src = ["filing:0001045810-26-000088"]
    nvda = {
        "ticker": "NVDA",
        "headline": "Fell after results",
        "move": {"text": "Down 14.0% after the 8-K", "source_ids": ["prices:NVDA"]},
        "reasons": [{"text": f"Reason {w}", "source_ids": src} for w in ("A", "B", "C", "D")],
        "bull": [{"text": "Bull point", "source_ids": src}],
        "change_view": [{"evidence": "Outlook", "changes_if": "It improves", "source_ids": src}],
        "missing_data": ["No segment figures in the packet"],
        "confidence": "low",
    }
    final = {"items": [nvda], "brief": {"changed": "NVDA fell."}, "portfolio_note": "Note."}
    (run_dir / "reports" / "final.json").write_text(json.dumps(final))
    final, _ = validate.validate_run(run_dir)
    return final, m, build_digest(con, WATCH, SETTINGS, NOW)


def test_short_report_keeps_the_main_points_and_the_file_has_the_rest(report):
    short = report_render.render(*report, as_html=True, short=True)
    page = report_render.render_page(*report)
    for text in ("Down 14.0%", "Reason C", "Outlook → It improves", "Decision desk"):
        assert text in short and (text in page or "Outlook" in text)
    for text in ("Bull point", "Reason D", "No segment figures in the data", "Note."):
        assert text not in short and text in page
    assert "the full report, attached" in short and "attached" not in page
    assert page.startswith("<!doctype html>") and "blockquote expandable" not in page
