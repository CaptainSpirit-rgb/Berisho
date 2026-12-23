"""Command-line entry point: `market-intel <command>`."""

from __future__ import annotations

import argparse
import logging
import os

from market_intel import config
from market_intel.storage import db

log = logging.getLogger("market_intel")


def cmd_init_db(args: argparse.Namespace) -> int:
    path = args.db or config.db_path()
    con = db.connect(path)
    db.init_schema(con)
    n = db.sync_watchlist(con, config.load_watchlist())
    log.info("Initialised %s (%d tables, %d watchlist tickers)", path, len(db.list_tables(con)), n)
    con.close()
    return 0


def cmd_watchlist(args: argparse.Namespace) -> int:
    for s in config.load_watchlist():
        print(f"{s.symbol:<6} CIK {s.cik or '-':<8} {s.sector_etf or '-':<4} {s.name}")
    return 0


def _open_db(args: argparse.Namespace):
    con = db.connect(args.db or config.db_path())
    db.init_schema(con)
    db.sync_watchlist(con, config.load_watchlist())
    return con


def _price_symbols(settings: dict) -> list[str]:
    """Watchlist, holdings from the portfolio file, the regime benchmark (SPY by default)
    and the watchlist's sector funds (for the research desk's sector comparison)."""
    watchlist = config.load_watchlist()
    symbols = [s.symbol for s in watchlist]
    symbols += [p.symbol for p in _positions(settings)]
    benchmark = settings.get("benchmark", {}).get("symbol")
    if benchmark:
        symbols.append(benchmark)
    symbols += [s.sector_etf for s in watchlist if s.sector_etf]
    symbols += [peer for s in watchlist for peer, _ in s.peers]
    from market_intel.research.market import index_symbols

    symbols += index_symbols(settings)  # S&P 500 and Nasdaq for the report's market line
    from market_intel.signals.regime import regime_symbols

    symbols += regime_symbols(settings)  # VIX and credit funds for the regime vote
    return list(dict.fromkeys(symbols))


def _positions(settings: dict):
    from market_intel.research.packet import research_settings
    from market_intel.research.portfolio import load_portfolio

    path = config.REPO_ROOT / research_settings(settings)["portfolio_file"]
    try:
        return load_portfolio(path)
    except (ValueError, KeyError, TypeError) as exc:
        log.error("Could not read %s: %s", path, exc)
        return []


def _collect_prices(con, settings: dict) -> bool:
    import datetime as dt

    from market_intel.collectors import prices
    from market_intel.market_days import last_close_day

    results = prices.collect_prices(
        con,
        _price_symbols(settings),
        lookback_days=int(settings.get("prices", {}).get("lookback_days", 400)),
        expected=last_close_day(dt.datetime.now(dt.UTC)),
    )
    failed = [s for s, n in results.items() if n < 0]
    if failed:
        log.error("Price collection failed for: %s", ", ".join(failed))
    return not failed


def _collect_filings(con, settings: dict) -> bool:
    from market_intel.collectors import edgar

    config.load_env()
    sec = settings.get("sec", {})
    try:
        client = edgar.SecClient(
            max_requests_per_second=float(sec.get("max_requests_per_second", 10))
        )
    except edgar.MissingUserAgentError as exc:
        log.error("%s", exc)
        return False
    results = edgar.collect_filings(
        con,
        config.load_watchlist(),
        client,
        forms=sec.get("forms") or edgar.DEFAULT_FORMS,
        lookback_days=int(sec.get("filings_lookback_days", 365)),
        form4_lookback_days=int(sec.get("form4_lookback_days", 90)),
    )
    failed = [r.symbol for r in results if r.error]
    if failed:
        log.error("Filings collection failed for: %s", ", ".join(failed))

    # Text of recent 8-Ks (main document + press-release exhibits) for the briefs.
    import datetime as dt

    from market_intel.collectors import filing_text
    from market_intel.research.packet import research_settings

    # As far back as the research packets show filings: the PC doesn't run every day, and a
    # filing older than the digest's window would otherwise never get its text.
    days = max(
        int(settings.get("digest", {}).get("filings_days", 7)),
        int(research_settings(settings)["filings_days"]),
    )
    done, text_failed = filing_text.collect_filing_text(
        con,
        client,
        [s.symbol for s in config.load_watchlist()],
        dt.datetime.now(dt.UTC).replace(tzinfo=None) - dt.timedelta(days=days),
    )
    log.info("Fetched text for %d recent 8-K filing(s)", done)
    if text_failed:
        log.warning("Filing text failed for %d filing(s); retried next run", len(text_failed))
    return not failed


def _collect_news(con, settings: dict) -> bool:
    from market_intel.collectors import news

    results = news.collect_news(
        con,
        [s.symbol for s in config.load_watchlist()],
        count=int((settings.get("news") or {}).get("fetch_count", news.DEFAULT_COUNT)),
    )
    failed = [s for s, n in results.items() if n < 0]
    log.info("Stored %d new headline(s)", sum(n for n in results.values() if n > 0))
    if failed:
        log.error("News collection failed for: %s", ", ".join(failed))
    return not failed


def _collect_calendar(con, settings: dict) -> None:
    """Next earnings dates (Yahoo, best effort): a failure only logs a warning."""
    from market_intel.collectors import calendar

    symbols = [s.symbol for s in config.load_watchlist()]
    symbols += [p.symbol for p in _positions(settings)]
    found = calendar.collect_calendar(con, list(dict.fromkeys(symbols)))
    known = {s: d for s, d in found.items() if d}
    log.info(
        "Next earnings dates: %s",
        ", ".join(f"{s} {d}" for s, d in known.items()) or "none found",
    )


def _export_data(con, d, a, settings: dict) -> bool:
    """Push the day's data file to the digest-data branch for the scheduled Claude run."""
    from market_intel.delivery import export

    exp = settings.get("export", {})
    files = export.export_files(export.build_export(con, d, a, settings))
    try:
        commit = export.push_to_branch(
            config.REPO_ROOT,
            files,
            branch=exp.get("branch", "digest-data"),
            message=f"Digest data {d.as_of or ''}".strip(),
        )
    except (export.GitPushError, OSError) as exc:
        log.error("Could not push the digest data file: %s", exc)
        return False
    log.info("Digest data pushed to %s (%s)", exp.get("branch", "digest-data"), commit[:8])
    return True


def _score_sentiment(con, settings: dict, required: bool = False) -> bool:
    """FinBERT-score new headlines, rebuild the daily summary and write sentiment signals.
    Without the optional FinBERT install this is skipped (an error only if ``required``)."""
    from market_intel.signals import regime, sentiment

    cfg = sentiment.sentiment_settings(settings)
    if not cfg["enabled"] and not required:
        return True
    pending = con.execute("SELECT count(*) FROM news WHERE sentiment_score IS NULL").fetchone()[0]
    if pending:
        if not sentiment.finbert_available():
            msg = "FinBERT isn't installed (pip install -e .[sentiment]); %d headlines unscored"
            (log.error if required else log.info)(msg, pending)
            if required:
                return False
        else:
            scorer = sentiment.FinBertScorer(cfg["model"], int(cfg["batch_size"]))
            sentiment.score_unscored(con, scorer)
    sentiment.refresh_daily(con)
    reg = regime.assess(con, settings).get("regime")
    symbols = [s.symbol for s in config.load_watchlist()]
    results = sentiment.detect(
        con, symbols, settings, regime=reg, securities=config.load_watchlist()
    )
    for r in results:
        log.info("Sentiment %-6s %s", r.symbol, sentiment.describe(r, cfg))
        for sig in r.signals:
            log.info("  SIGNAL %s", sentiment.flag_text(sig))
    return True


def _build(con, args: argparse.Namespace, problems: list[str] | None = None):
    from market_intel.delivery import analysis, digest

    config.load_env()
    settings = config.load_settings()
    d = digest.build_digest(con, config.load_watchlist(), settings)
    d.problems = list(problems or [])
    if getattr(args, "no_llm", False):
        a, reason = None, "--no-llm was given"
    else:
        from market_intel.llm import briefs

        a, reason = briefs.generate(con, d, settings)
    if a is None:
        from market_intel.collectors.filing_text import filing_text_lookup

        log.info("Using rule-based notes: %s", reason)
        a = analysis.rule_based(d, settings, note=reason, filing_text=filing_text_lookup(con))
    return d, a, settings


def _with_version_problems(problems: list[str] | None) -> tuple[list[str], dict]:
    """Problems plus a warning when this copy of the app is behind GitHub main."""
    from market_intel.delivery import export as export_mod

    problems = list(problems or [])
    version = export_mod.code_status(config.REPO_ROOT)
    behind = export_mod.behind_warning(version)
    if behind:
        log.warning("%s", behind)
        problems.append(behind)
    return problems, version


def _send_html(html_text: str, plain: str, what: str) -> bool:
    from market_intel.delivery import telegram

    try:
        client = telegram.TelegramClient(telegram.TelegramConfig.from_env())
        n = client.send_html(html_text)
    except telegram.TelegramError as exc:
        log.error("%s", exc)
        log.error("%s not sent; printing it here instead.", what)
        print(plain)
        return False
    log.info("%s sent to Telegram (%d message%s)", what, n, "" if n == 1 else "s")
    return True


def _send_page(page: str, name: str) -> None:
    """The full report as a file after the short message. Best effort: the report is out."""
    from market_intel.delivery import telegram

    try:
        client = telegram.TelegramClient(telegram.TelegramConfig.from_env())
        client.send_document(name, page.encode("utf-8"), "The full report")
    except telegram.TelegramError as exc:
        log.warning("The full report file wasn't sent: %s", exc)
        return
    log.info("Full report sent to Telegram as %s", name)


def _deliver_report(
    args: argparse.Namespace, export: bool = False, problems: list[str] | None = None
) -> bool:
    """The daily analytical report: Claude's read first, raw numbers at the bottom.

    Builds the digest data, prepares a research run that covers every watchlist stock,
    runs the agents (headless Claude Code on the subscription: free), validates what
    they wrote, then sends one message. If Claude can't run or nothing passes the
    checks, the classic digest goes out instead, with the reason at the top.
    """
    from market_intel.delivery import render
    from market_intel.delivery import report as report_render
    from market_intel.research.market import report_settings
    from market_intel.research.packet import research_settings
    from market_intel.research.runner import run_agents
    from market_intel.research.store import save_run
    from market_intel.research.validate import validate_run

    problems, version = _with_version_problems(problems)
    con = _open_db(args)
    d, a, settings = _build(con, args, problems)
    d.code_commit = version.get("commit")
    rcfg = report_settings(settings)
    bench = settings.get("benchmark", {}).get("symbol", "SPY")
    exported = True
    if export and not args.dry_run and settings.get("export", {}).get("push", False):
        exported = _export_data(con, d, a, settings)

    run_dir = _research_dir(settings, None)
    manifest = _build_packets(
        con, settings, run_dir, fetch=not getattr(args, "no_fetch", False), cover_watchlist=True
    )
    con.close()  # the agents only read files; don't hold the database for 20 minutes
    final = validation = None
    claude_failed = False
    if getattr(args, "no_llm", False):
        reason = "--no-llm was given"
    elif not manifest["tickers"]:
        reason = "no stocks to report on"
    else:
        result = run_agents(run_dir, config.REPO_ROOT, research_settings(settings))
        reason = result.reason
        if result.ok:
            if result.unfinished:
                log.warning("Claude's report is incomplete: %s", result.unfinished)
                d.problems = [*d.problems, result.unfinished]
            final, validation = validate_run(run_dir)
            if not validation["summary"]["publishable"]:
                reason, final = "none of Claude's claims passed the checks", None
        claude_failed = final is None
    con = _open_db(args)
    try:
        if final is None:
            log.error("Claude report not available: %s", reason)
            save_run(con, manifest, None, None, "skipped", reason)
            if not rcfg.get("fallback_to_digest", True):
                return False
            d.problems = [
                *d.problems,
                f"Claude's analytical report couldn't be written today ({reason}), so this "
                "is the standard digest.",
            ]
            text = render.render_text(d, a)
            # The digest still goes out, but a failed Claude run (bad login, usage limit)
            # makes the exit code 1 so Task Scheduler shows it. --no-llm is not a failure.
            ok = exported and not claude_failed
            if args.dry_run:
                print(text)
                return ok
            return _send_html(render.render_html(d, a), text, "Digest") and ok

        raw = str(rcfg.get("raw_data", "bottom"))
        short = str(rcfg.get("telegram", "short")) == "short"
        text = report_render.render(final, manifest, d, as_html=False, raw_data=raw, short=short)
        page = report_render.render_page(final, manifest, d, raw_data=raw)
        (run_dir / report_render.PAGE_FILE).write_text(page, encoding="utf-8")
        if args.dry_run:
            print(text)
            save_run(con, manifest, final, validation, "dry_run", benchmark=bench)
            return exported
        html_text = report_render.render(
            final, manifest, d, as_html=True, raw_data=raw, short=short
        )
        sent = _send_html(html_text, text, "Daily report")
        if sent and short:
            _send_page(page, f"berisho-report-{manifest['run_date']}.html")
        save_run(con, manifest, final, validation, "sent" if sent else "failed", benchmark=bench)
        return sent and exported
    finally:
        con.close()


def _deliver_digest(
    con, args: argparse.Namespace, export: bool = False, problems: list[str] | None = None
) -> bool:
    """Print the digest (--dry-run) or send it to Telegram. If sending fails, the digest is
    printed to the console instead so the run's output isn't lost, and False is returned.
    With ``export`` (run-daily, not dry run), the day's data file is also pushed.
    ``problems`` (failed collectors etc.) are shown at the top of the digest."""
    from market_intel.delivery import render

    problems, version = _with_version_problems(problems)
    d, a, settings = _build(con, args, problems)
    d.code_commit = version.get("commit")
    exported = True
    if export and not args.dry_run and settings.get("export", {}).get("push", False):
        exported = _export_data(con, d, a, settings)
    text = render.render_text(d, a)
    if args.dry_run:
        print(text)
        return True
    return _send_html(render.render_html(d, a), text, "Digest") and exported


def _telegram_client():
    from market_intel.delivery import telegram

    config.load_env()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env first (from @BotFather).")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return telegram, telegram.TelegramClient(telegram.TelegramConfig(token, chat_id))


def cmd_telegram_chat_id(args: argparse.Namespace) -> int:
    """Print the chat ids of recent conversations with the bot."""
    telegram, client = _telegram_client()
    try:
        bot = client.get_me()
        chats = client.recent_chats()
    except telegram.TelegramError as exc:
        log.error("%s", exc)
        return 1
    print(f"Bot: @{bot.get('username')}")
    if not chats:
        print(
            f"No messages found. Open Telegram, send any message to @{bot.get('username')}, "
            "then run this again."
        )
        return 1
    for chat in chats:
        who = (
            chat.get("title")
            or " ".join(p for p in (chat.get("first_name"), chat.get("last_name")) if p)
            or chat.get("username", "")
        )
        print(f"  TELEGRAM_CHAT_ID={chat['id']}   ({chat.get('type')}: {who})")
    print("Copy the line for your own chat into .env.")
    return 0


def cmd_telegram_test(args: argparse.Namespace) -> int:
    """Send a short test message to TELEGRAM_CHAT_ID."""
    telegram, client = _telegram_client()
    if not client.cfg.chat_id:
        raise SystemExit(
            "Set TELEGRAM_CHAT_ID in .env first (run `market-intel telegram-chat-id`)."
        )
    try:
        client.send_text("market-intel: Telegram delivery works.")
    except telegram.TelegramError as exc:
        log.error("%s", exc)
        return 1
    print("Test message sent. Check Telegram.")
    return 0


def cmd_collect_prices(args: argparse.Namespace) -> int:
    con = _open_db(args)
    ok = _collect_prices(con, config.load_settings())
    con.close()
    return 0 if ok else 1


def cmd_collect_filings(args: argparse.Namespace) -> int:
    con = _open_db(args)
    ok = _collect_filings(con, config.load_settings())
    con.close()
    return 0 if ok else 1


def cmd_score_sentiment(args: argparse.Namespace) -> int:
    con = _open_db(args)
    ok = _score_sentiment(con, config.load_settings(), required=True)
    con.close()
    return 0 if ok else 1


def cmd_digest(args: argparse.Namespace) -> int:
    con = _open_db(args)
    ok = _deliver_digest(con, args)
    con.close()
    return 0 if ok else 1


def cmd_report(args: argparse.Namespace) -> int:
    """The analytical report from stored data (no collection)."""
    return 0 if _deliver_report(args) else 1


def cmd_run_daily(args: argparse.Namespace) -> int:
    """Collect everything, then send (or with --dry-run, print) the daily report (or the
    classic digest when ``report.enabled`` is false). A failed collector doesn't stop the
    message (it runs on whatever is stored), but the exit code reports the failure."""
    from market_intel.research.market import report_settings

    settings = config.load_settings()
    con = _open_db(args)
    ok_prices = _collect_prices(con, settings)
    ok_filings = _collect_filings(con, settings)
    ok_news = _collect_news(con, settings)
    ok_candidates = _refresh_candidates(con, settings)
    ok_sentiment = _score_sentiment(con, settings)
    _collect_calendar(con, settings)
    problems = [
        text
        for ok, text in (
            (ok_prices, "Some prices could not be fetched from Yahoo (see the run log)."),
            (ok_filings, "Some SEC filings could not be fetched (see the run log)."),
            (ok_news, "Some news headlines could not be fetched."),
            (
                ok_candidates,
                "S&P 500 candidates could not be fully refreshed (see log).",
            ),
        )
        if not ok
    ]
    if report_settings(settings)["enabled"]:
        con.close()
        ok_sent = _deliver_report(args, export=True, problems=problems)
    else:
        ok_sent = _deliver_digest(con, args, export=True, problems=problems)
        con.close()
    ok_data = ok_prices and ok_filings and ok_news and ok_sentiment and ok_candidates
    return 0 if ok_data and ok_sent else 1


def cmd_collect_news(args: argparse.Namespace) -> int:
    con = _open_db(args)
    ok = _collect_news(con, config.load_settings())
    con.close()
    return 0 if ok else 1


def cmd_export_data(args: argparse.Namespace) -> int:
    """Build the digest from stored data and push the day's data file (no Telegram)."""
    con = _open_db(args)
    d, a, settings = _build(con, args)
    ok = _export_data(con, d, a, settings)
    con.close()
    return 0 if ok else 1


# ------------------------------------------------------------------ weekly screener
PRICE_LOOKBACK_DAYS = 400  # enough for the 200-day average in the market overview


def _open_screen_db(args: argparse.Namespace):
    from market_intel import screener

    con = _open_db(args)
    screener.init_schema(con)
    return con


def _sec_client(settings: dict):
    from market_intel.collectors import edgar

    config.load_env()
    sec = settings.get("sec", {})
    return edgar.SecClient(max_requests_per_second=float(sec.get("max_requests_per_second", 10)))


def _collect_screen_data(con, settings: dict, zip_path: str | None, download: bool) -> bool:
    """Universe + SEC financials. Default universe is the S&P 500 (financials fetched per
    company); ``screener.universe: all_listed`` uses every listed stock and the bulk zip."""
    from pathlib import Path

    from market_intel.collectors import edgar
    from market_intel.screener import facts, universe

    try:
        client = _sec_client(settings)
    except edgar.MissingUserAgentError as exc:
        log.error("%s", exc)
        return False
    scfg = settings.get("screener", {}) or {}
    if scfg.get("universe", "sp500") == "sp500":
        try:
            n = universe.refresh_sp500(con)
        except Exception as exc:  # noqa: BLE001 - fall back to last week's list
            n = con.execute("SELECT count(*) FROM screen_universe").fetchall()[0][0]
            log.error("S&P 500 list refresh failed (%s); using the stored list of %d", exc, n)
            if not n:
                return False
        else:
            log.info("Universe: %d S&P 500 companies", n)
        ciks = [r[0] for r in con.execute("SELECT cik FROM screen_universe").fetchall()]
        rows, failed = facts.fetch_companies(con, client, ciks)
        log.info("Financials: %d facts loaded; %d companies failed", rows, len(failed))
        return len(failed) < len(ciks)

    n = universe.refresh(con, client, scfg.get("exchanges") or universe.DEFAULT_EXCHANGES)
    log.info("Universe: %d listed companies", n)

    path = Path(zip_path) if zip_path else config.REPO_ROOT / "data" / "companyfacts.zip"
    if download or not path.exists():
        log.info("Downloading SEC companyfacts.zip (over 1 GB, takes a while) to %s", path)
        facts.download_bulk_zip(client, path)
    ciks = {r[0] for r in con.execute("SELECT cik FROM screen_universe").fetchall()}
    companies, rows = facts.ingest_bulk_zip(con, path, ciks)
    log.info("Financials: %d companies, %d facts loaded", companies, rows)

    with_facts = {r[0] for r in con.execute("SELECT DISTINCT cik FROM xbrl_facts").fetchall()}
    todo = universe.missing_sic(con, with_facts)
    if todo:
        log.info("Looking up industry codes for %d companies (first run is slow)", len(todo))
        universe.fill_sic(con, client, todo)
    return True


def _collect_screen_prices(con, settings: dict, start) -> bool:
    import datetime as dt

    from market_intel.screener import backtest, market, prices

    tickers = [r[0] for r in con.execute("SELECT ticker FROM screen_universe").fetchall()]
    tickers += market.market_symbols(settings)
    bench = backtest.bt_settings(settings).get("benchmark")
    if bench:
        tickers.append(bench)
    today = dt.datetime.now(dt.UTC).date()
    rows, missing = prices.collect(con, tickers, start, today + dt.timedelta(days=1))
    log.info("Prices: %d rows; %d tickers returned nothing", rows, len(missing))
    return rows > 0


def _save_changes(con, settings: dict) -> bool:
    """Work out and save today's "what changed" candidates. False when prices are too old."""
    import datetime as dt

    from market_intel.screener import changes

    sp500 = (settings.get("screener") or {}).get("universe", "sp500") == "sp500"
    if not sp500 or not changes.change_settings(settings)["enabled"]:
        return True
    now = dt.datetime.now(dt.UTC)
    known = {s.symbol for s in config.load_watchlist()} | {p.symbol for p in _positions(settings)}
    payload = changes.build(con, settings, now, known)
    if payload is None:
        return False
    changes.save(con, now.date(), payload)
    log.info(
        "Candidates: %s (prices to %s)",
        ", ".join(c["ticker"] for c in payload["changes"]) or "nothing new",
        payload["price_date"],
    )
    return True


def _refresh_candidates(con, settings: dict) -> bool:
    """The daily part of the screener: S&P 500 prices, financials of companies that just
    reported, then the "what changed" list. Never stops the daily report."""
    import datetime as dt

    from market_intel import screener
    from market_intel.collectors import edgar
    from market_intel.screener import changes, universe

    scfg = settings.get("screener") or {}
    if not changes.change_settings(settings)["enabled"] or scfg.get("universe", "sp500") != "sp500":
        return True
    screener.init_schema(con)
    today = dt.datetime.now(dt.UTC).date()
    members, updated = con.execute(
        "SELECT count(*), max(updated_at) FROM screen_universe"
    ).fetchone()
    if not members:
        log.info("No S&P 500 data yet: run `market-intel run-weekly` once for candidates")
        return True
    try:
        if (today - updated.date()).days >= 7:
            try:
                universe.refresh_sp500(con)
            except Exception as exc:  # noqa: BLE001 - the stored list is nearly always right
                log.warning("S&P 500 list refresh failed (%s); using the stored one", exc)
        # The whole history each day: Yahoo restates it after a split, and a half-updated
        # series would look like a crash.
        start = today - dt.timedelta(days=PRICE_LOOKBACK_DAYS)
        ok = _collect_screen_prices(con, settings, start)
        try:
            ok = changes.refresh_reports(con, _sec_client(settings), today) and ok
        except edgar.MissingUserAgentError as exc:
            log.error("%s", exc)
            ok = False
        return _save_changes(con, settings) and ok
    except Exception:
        log.exception("Refreshing the S&P 500 candidates failed")
        return False


def _screen_and_deliver(con, args: argparse.Namespace, settings: dict) -> bool:
    import datetime as dt

    from market_intel.screener import market, screen

    as_of = (
        dt.date.fromisoformat(args.date)
        if getattr(args, "date", None)
        else (dt.datetime.now(dt.UTC).date())
    )
    cfg = screen.screen_settings(settings)
    top_n = int(cfg["top_n"])
    result = screen.run_screen(con, as_of, settings)
    previous = screen.previous_tickers(con, as_of)
    screen.save_results(con, result, top_n)
    watch = {s.symbol for s in config.load_watchlist()}
    text = (
        market.render_overview(*market.overview(con, as_of, settings))
        + "\n\n"
        + screen.render_section(result, top_n, previous, watch)
    )
    log.info("Screen: %d passed; excluded %s", len(result.candidates), result.excluded)
    if not getattr(args, "date", None):  # not when replaying an earlier day
        _save_changes(con, settings)
    if args.dry_run:
        print(text)
        return True
    from market_intel.delivery import telegram

    config.load_env()
    try:
        telegram.TelegramClient(telegram.TelegramConfig.from_env()).send_text(text)
    except telegram.TelegramError as exc:
        log.error("%s", exc)
        log.error("Screen not sent; printing it here instead.")
        print(text)
        return False
    log.info("Screen sent to Telegram")
    return True


def cmd_screen_collect(args: argparse.Namespace) -> int:
    con = _open_screen_db(args)
    ok = _collect_screen_data(con, config.load_settings(), args.zip, args.download)
    con.close()
    return 0 if ok else 1


def cmd_screen_prices(args: argparse.Namespace) -> int:
    import datetime as dt

    con = _open_screen_db(args)
    start = (
        dt.date.fromisoformat(args.start)
        if args.start
        else dt.datetime.now(dt.UTC).date() - dt.timedelta(days=PRICE_LOOKBACK_DAYS)
    )
    ok = _collect_screen_prices(con, config.load_settings(), start)
    con.close()
    return 0 if ok else 1


def cmd_screen(args: argparse.Namespace) -> int:
    con = _open_screen_db(args)
    ok = _screen_and_deliver(con, args, config.load_settings())
    con.close()
    return 0 if ok else 1


def cmd_run_weekly(args: argparse.Namespace) -> int:
    """Refresh universe, financials and latest prices, then send (or print) the screen."""
    import datetime as dt

    settings = config.load_settings()
    con = _open_screen_db(args)
    ok_data = _collect_screen_data(con, settings, None, download=True)
    ok_px = _collect_screen_prices(
        con, settings, dt.datetime.now(dt.UTC).date() - dt.timedelta(days=PRICE_LOOKBACK_DAYS)
    )
    ok_sent = _screen_and_deliver(con, args, settings)
    con.close()
    return 0 if ok_data and ok_px and ok_sent else 1


def cmd_screen_backtest(args: argparse.Namespace) -> int:
    import datetime as dt
    from pathlib import Path

    from market_intel.screener import backtest, screen

    settings = config.load_settings()
    con = _open_screen_db(args)
    top_n = args.top_n or int(screen.screen_settings(settings)["top_n"])
    try:
        periods, summary = backtest.run_backtest(
            con,
            settings,
            start=dt.date.fromisoformat(args.start) if args.start else None,
            end=dt.date.fromisoformat(args.end) if args.end else None,
            top_n=top_n,
        )
    except ValueError as exc:
        log.error("%s", exc)
        return 1
    finally:
        con.close()
    report = backtest.render_report(periods, summary, top_n, settings)
    out = (
        Path(args.out)
        if args.out
        else (config.REPO_ROOT / "data" / "backtests" / f"screen_backtest_{dt.date.today()}.md")
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(report)
    log.info("Report written to %s", out)
    return 0


# ------------------------------------------------------------------ research desk
def _research_root(settings: dict):
    from market_intel.research.packet import research_settings

    root = config.REPO_ROOT / research_settings(settings)["out_dir"]
    return root


def _research_dir(settings: dict, date: str | None, newest: bool = False):
    import datetime as dt

    root = _research_root(settings)
    if date:
        return root / date
    if newest:
        runs = sorted(p for p in root.glob("????-??-??") if p.is_dir()) if root.exists() else []
        if runs:
            return runs[-1]
    return root / dt.datetime.now(dt.UTC).date().isoformat()


def _build_packets(con, settings: dict, run_dir, fetch: bool, cover_watchlist: bool = False):
    from market_intel import screener
    from market_intel.research import packet

    screener.init_schema(con)  # xbrl_facts lives in the screener tables
    client = None
    if fetch:
        from market_intel.collectors import edgar

        try:
            client = _sec_client(settings)
        except edgar.MissingUserAgentError as exc:
            log.warning("Not fetching SEC financials: %s", exc)
    manifest = packet.build_run(
        con,
        config.load_watchlist(),
        _positions(settings),
        settings,
        run_dir,
        sec_client=client,
        cover_watchlist=cover_watchlist,
    )
    for t in manifest["tickers"]:
        log.info("Research %-5s %-5s %s", t["symbol"], t["depth"], "; ".join(t["reasons"]))
    if manifest["holdings_not_on_watchlist"]:
        log.warning(
            "Holdings not on the watchlist get no filings or news: %s (add them to "
            "config/watchlist.yaml)",
            ", ".join(manifest["holdings_not_on_watchlist"]),
        )
    return manifest


def cmd_research_packets(args: argparse.Namespace) -> int:
    settings = config.load_settings()
    con = _open_db(args)
    run_dir = _research_dir(settings, args.date)
    manifest = _build_packets(con, settings, run_dir, fetch=not args.no_fetch)
    con.close()
    print(f"Research packets for {len(manifest['tickers'])} ticker(s) in {run_dir}")
    return 0


def cmd_research_validate(args: argparse.Namespace) -> int:
    from market_intel.research.validate import validate_run

    run_dir = _research_dir(config.load_settings(), args.date, newest=True)
    final, validation = validate_run(run_dir)
    s = validation["summary"]
    print(
        f"{run_dir}: {s['claims_total']} claims, {s['claims_removed']} removed, "
        f"{s['prose_flagged']} prose flags, {s['stances_given']} stance(s) given, "
        f"{s['stances_withheld']} withheld, publishable: {s['publishable']}"
    )
    for issue in validation["issues"][:30]:
        print(f"  - {issue['where']}: {issue['problem']}")
    return 0 if s["publishable"] else 1


def _send_research(con, settings: dict, run_dir, dry_run: bool) -> bool:
    import json

    from market_intel.delivery import research as render
    from market_intel.research.store import save_run

    manifest = json.loads((run_dir / "index.json").read_text(encoding="utf-8"))
    final_path = run_dir / "reports" / "final.validated.json"
    if not final_path.exists():
        log.error("No validated report in %s; run research-validate first", run_dir)
        return False
    final = json.loads(final_path.read_text(encoding="utf-8"))
    validation = json.loads((run_dir / "validation.json").read_text(encoding="utf-8"))
    bench = settings.get("benchmark", {}).get("symbol", "SPY")
    if dry_run:
        print(render.render(final, manifest.get("portfolio"), as_html=False))
        save_run(con, manifest, final, validation, "dry_run", benchmark=bench)
        return True
    from market_intel.delivery import telegram

    try:
        client = telegram.TelegramClient(telegram.TelegramConfig.from_env())
        n = client.send_html(render.render(final, manifest.get("portfolio"), as_html=True))
    except telegram.TelegramError as exc:
        log.error("%s", exc)
        print(render.render(final, manifest.get("portfolio"), as_html=False))
        save_run(con, manifest, final, validation, "failed", f"Telegram: {exc}", bench)
        return False
    log.info("Research desk sent to Telegram (%d message%s)", n, "" if n == 1 else "s")
    save_run(con, manifest, final, validation, "sent", benchmark=bench)
    return True


def cmd_research_send(args: argparse.Namespace) -> int:
    settings = config.load_settings()
    con = _open_db(args)
    ok = _send_research(
        con, settings, _research_dir(settings, args.date, newest=True), args.dry_run
    )
    con.close()
    return 0 if ok else 1


def _skip_research(con, settings: dict, manifest: dict, reason: str, dry_run: bool) -> None:
    from market_intel.delivery import research as render
    from market_intel.research.store import save_run

    log.error("Research desk skipped: %s", reason)
    save_run(con, manifest, None, None, "skipped", reason)
    if dry_run:
        return
    from market_intel.delivery import telegram

    try:
        telegram.TelegramClient(telegram.TelegramConfig.from_env()).send_text(
            render.render_skipped(manifest["run_date"], reason)
        )
    except telegram.TelegramError as exc:
        log.error("%s", exc)


def cmd_research_run(args: argparse.Namespace) -> int:
    """Packets -> agents (Claude Code, headless, subscription) -> validator -> Telegram."""
    from market_intel.research.packet import research_settings
    from market_intel.research.runner import run_agents
    from market_intel.research.validate import validate_run

    settings = config.load_settings()
    cfg = research_settings(settings)
    con = _open_db(args)
    run_dir = _research_dir(settings, None)
    manifest = _build_packets(con, settings, run_dir, fetch=not args.no_fetch)
    if not manifest["tickers"]:
        _skip_research(con, settings, manifest, "nothing to research", args.dry_run)
        con.close()
        return 0
    con.close()  # the agents only read files; don't hold the database open for 20 minutes
    result = run_agents(run_dir, config.REPO_ROOT, cfg)
    con = _open_db(args)
    if not result.ok:
        _skip_research(con, settings, manifest, result.reason, args.dry_run)
        con.close()
        return 1
    final, validation = validate_run(run_dir)
    if not validation["summary"]["publishable"]:
        _skip_research(con, settings, manifest, "no claims passed the checks", args.dry_run)
        con.close()
        return 1
    ok = _send_research(con, settings, run_dir, args.dry_run)
    con.close()
    return 0 if ok else 1


def cmd_weekly_report(args: argparse.Namespace) -> int:
    """Sunday deep dive: weekly packet -> Claude Code (subscription) -> checks -> Telegram.
    Without Claude, the numeric parts (week table, scorecard, earnings dates) still go out."""
    import datetime as dt
    import json

    from market_intel.delivery import weekly_report as render
    from market_intel.research.packet import research_settings
    from market_intel.research.runner import WEEKLY_PROMPT, run_agents
    from market_intel.research.weekly import build_weekly_run, validate_weekly

    settings = config.load_settings()
    con = _open_db(args)
    run_dir = _research_root(settings) / f"weekly-{dt.datetime.now(dt.UTC).date().isoformat()}"
    packet = build_weekly_run(con, config.load_watchlist(), _positions(settings), settings, run_dir)
    con.close()
    report, reason = None, ""
    if args.no_llm:
        reason = "--no-llm was given"
    else:
        result = run_agents(run_dir, config.REPO_ROOT, research_settings(settings), WEEKLY_PROMPT)
        reason = result.reason
        if result.ok:
            report, validation = validate_weekly(run_dir)
            if not validation["summary"]["publishable"]:
                report, reason = None, "none of Claude's claims passed the checks"
    if report is None:
        log.error("Weekly analysis not available: %s", reason)
    (run_dir / "weekly.status.json").write_text(
        json.dumps({"claude": report is not None, "reason": reason, "dry_run": args.dry_run}),
        encoding="utf-8",
    )
    claude_failed = report is None and not args.no_llm
    text = render.render(packet, report, as_html=False, reason=reason)
    if args.dry_run:
        print(text)
        return 1 if claude_failed else 0
    ok = _send_html(
        render.render(packet, report, as_html=True, reason=reason), text, "Weekly deep dive"
    )
    return 0 if ok and not claude_failed else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="market-intel", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-db", help="Create the DuckDB schema and load the watchlist")
    p.add_argument("--db", help="Override the database path")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("watchlist", help="Print the configured watchlist")
    p.set_defaults(func=cmd_watchlist)

    p = sub.add_parser("collect-prices", help="Fetch daily prices for the watchlist + benchmark")
    p.add_argument("--db", help="Override the database path")
    p.set_defaults(func=cmd_collect_prices)

    p = sub.add_parser("collect-filings", help="Fetch SEC EDGAR filings and Form 4 trades")
    p.add_argument("--db", help="Override the database path")
    p.set_defaults(func=cmd_collect_filings)

    p = sub.add_parser("collect-news", help="Fetch Yahoo Finance headlines for the watchlist")
    p.add_argument("--db", help="Override the database path")
    p.set_defaults(func=cmd_collect_news)

    p = sub.add_parser(
        "export-data", help="Push today's digest data file to the digest-data branch"
    )
    p.add_argument("--db", help="Override the database path")
    p.set_defaults(func=cmd_export_data)

    p = sub.add_parser(
        "score-sentiment",
        help="FinBERT-score new headlines and detect sentiment shifts / news-volume spikes",
    )
    p.add_argument("--db", help="Override the database path")
    p.set_defaults(func=cmd_score_sentiment)

    for name, func, help_ in (
        ("digest", cmd_digest, "Send the classic digest built from stored data to Telegram"),
        ("report", cmd_report, "Claude's analytical report from stored data (Claude Code)"),
        ("run-daily", cmd_run_daily, "Collect prices, filings, news; send the report; push data"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--db", help="Override the database path")
        p.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the digest to the console instead of sending it",
        )
        p.add_argument(
            "--no-llm",
            action="store_true",
            help="Skip Claude and use the rule-based notes (no API cost)",
        )
        if name != "digest":
            p.add_argument(
                "--no-fetch", action="store_true", help="Don't fetch missing SEC financials"
            )
        p.set_defaults(func=func)

    p = sub.add_parser("telegram-chat-id", help="Show chat ids that messaged your bot")
    p.set_defaults(func=cmd_telegram_chat_id)

    p = sub.add_parser("telegram-test", help="Send a test message to TELEGRAM_CHAT_ID")
    p.set_defaults(func=cmd_telegram_test)

    p = sub.add_parser("screen-collect", help="Load the S&P 500 list and its SEC financials")
    p.add_argument("--db", help="Override the database path")
    p.add_argument("--zip", help="all_listed universe only: use this companyfacts.zip")
    p.add_argument("--download", action="store_true", help="all_listed only: fresh zip")
    p.set_defaults(func=cmd_screen_collect)

    p = sub.add_parser("screen-prices", help="Fetch prices for the whole screener universe")
    p.add_argument("--db", help="Override the database path")
    p.add_argument("--start", help="First date (YYYY-MM-DD); default 400 days ago")
    p.set_defaults(func=cmd_screen_prices)

    for name, func, help_ in (
        ("screen", cmd_screen, "Run the screen on stored data and send the candidates"),
        ("run-weekly", cmd_run_weekly, "Refresh screener data, then send the candidates"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--db", help="Override the database path")
        p.add_argument("--dry-run", action="store_true", help="Print instead of sending")
        if name == "screen":
            p.add_argument("--date", help="Screen as of this date (YYYY-MM-DD)")
        p.set_defaults(func=func)

    p = sub.add_parser("screen-backtest", help="Replay the screen on past dates (point-in-time)")
    p.add_argument("--db", help="Override the database path")
    p.add_argument("--start", help="First rebalance date (default from settings)")
    p.add_argument("--end", help="Last rebalance date (default: latest price)")
    p.add_argument("--top-n", type=int, help="Picks per date (default from settings)")
    p.add_argument("--out", help="Where to write the Markdown report")
    p.set_defaults(func=cmd_screen_backtest)

    p = sub.add_parser("research-packets", help="Pick tickers and build the research packets")
    p.add_argument("--db", help="Override the database path")
    p.add_argument("--date", help="Run folder name (default: today, UTC)")
    p.add_argument("--no-fetch", action="store_true", help="Don't fetch missing SEC financials")
    p.set_defaults(func=cmd_research_packets)

    p = sub.add_parser("research-validate", help="Check the agents' reports (citations, numbers)")
    p.add_argument("--date", help="Run folder (default: newest)")
    p.set_defaults(func=cmd_research_validate)

    p = sub.add_parser("research-send", help="Send the validated research report to Telegram")
    p.add_argument("--db", help="Override the database path")
    p.add_argument("--date", help="Run folder (default: newest)")
    p.add_argument("--dry-run", action="store_true", help="Print instead of sending")
    p.set_defaults(func=cmd_research_send)

    p = sub.add_parser("research-run", help="Packets, agents (Claude Code), checks, then Telegram")
    p.add_argument("--db", help="Override the database path")
    p.add_argument("--dry-run", action="store_true", help="Print instead of sending")
    p.add_argument("--no-fetch", action="store_true", help="Don't fetch missing SEC financials")
    p.set_defaults(func=cmd_research_run)

    p = sub.add_parser("weekly-report", help="Sunday deep dive written by Claude Code")
    p.add_argument("--db", help="Override the database path")
    p.add_argument("--dry-run", action="store_true", help="Print instead of sending")
    p.add_argument("--no-llm", action="store_true", help="Numbers only, skip Claude")
    p.set_defaults(func=cmd_weekly_report)
    return parser


# Long runs that Task Scheduler starts: they get a log file and keep the PC awake.
LOGGED_COMMANDS = {"run-daily", "report", "run-weekly", "weekly-report", "research-run"}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.command not in LOGGED_COMMANDS:
        return args.func(args)
    from pathlib import Path

    from market_intel import runtime

    db = getattr(args, "db", None)
    folder = Path(db).parent / "logs" if db else config.REPO_ROOT / "data" / "logs"
    with runtime.log_to_file(folder, args.command), runtime.keep_awake():
        try:
            code = args.func(args)
        except Exception:
            log.exception("%s stopped with an error", args.command)
            raise
        log.info("%s finished with exit code %d", args.command, code)
        return code


if __name__ == "__main__":
    raise SystemExit(main())
