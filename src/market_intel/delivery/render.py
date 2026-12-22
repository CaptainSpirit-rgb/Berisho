"""Lay out the digest for reading: plain text for the console and HTML for Telegram.

Order: a scorecard (a narrow table that fits a phone, with the regime), a short summary,
the items worth attention (with what / why / bull / bear / check next, source links and
headlines), background lines for the rest of the watchlist, filings no item covers and the
weekly candidates. Each fact appears once; ``raw_data_*`` is the full reference block for
the analytical report. The footer says who wrote the analysis (Claude or the rule-based fallback)
and what it cost.
"""

from __future__ import annotations

import datetime as dt
import html
import textwrap

from market_intel.delivery.analysis import Analysis, Item
from market_intel.delivery.digest import (
    Candidates,
    Digest,
    _local,
    _money,
    _pct,
    describe_items,
)
from market_intel.screener.screen import fmt_money

DISCLAIMER = "Decision support only, not financial advice."


def _table(d: Digest) -> list[str]:
    lines = [f"{'':<5}{'CLOSE':>8}{'1D':>7}{'5D':>7}{'VOL':>6}"]
    rows = list(d.rows) + ([d.market] if d.market else [])
    for t in rows:
        if t.close is None:
            lines.append(f"{t.symbol:<5}  no data yet")
            continue
        vol = f"{t.volume_ratio:.1f}x" if t.volume_ratio is not None else "-"
        lines.append(
            f"{t.symbol:<5}{t.close:>8.2f}{_pct(t.change_1d_pct):>7}"
            f"{_pct(t.change_5d_pct):>7}{vol:>6}"
        )
    return lines


def _regime_line(d: Digest) -> str:
    from market_intel.signals.regime import describe

    return f"Regime: {describe(d.regime)}"


def _filing_lines(d: Digest) -> list[tuple[str, str | None]]:
    out = []
    for f in d.filings:
        when = _local(f["accepted_at"], d.display_tz) if f["accepted_at"] else str(f["filed_date"])
        desc = describe_items(f["items"]) if f["form_type"].startswith("8-K") else ""
        out.append((f"{when} {f['symbol']} {f['form_type']} {desc}".rstrip(), f["url"]))
    return out


def other_filings(d: Digest, cited: set[str]) -> list[tuple[str, str | None]]:
    """Filings the message doesn't link to elsewhere, with routine ones named as such."""
    out = []
    for f in d.filings:
        if f["url"] and f["url"] in cited:
            continue
        event = f.get("event")
        desc = describe_items(f["items"]) if event else ""
        if event and event.label:
            desc = f"{event.kind + ': ' if event.kind == 'routine' else ''}{event.label}"
        day = (f["accepted_at"] or f["filed_date"]).strftime("%d %b").lstrip("0")
        out.append((f"{day} {f['symbol']} {f['form_type']} {desc}".rstrip(), f["url"]))
    return out


def _headline_rows(d: Digest, symbol: str) -> list[tuple[str, dict]]:
    """(label, headline) pairs for an item: the likely driver of a big move comes first."""
    move = d.moves.get(symbol)
    lead = []
    if move and move.driver:
        lead = [("Likely driver", move.driver)]
    elif move and move.peer_news:
        lead = [("Peer news", move.peer_news)]
    return lead + [("News", n) for n in d.headlines(symbol)]


def _sentiment_problem(d: Digest) -> str:
    """The sentiment note, only when scoring isn't running at all (FinBERT missing)."""
    return d.sentiment_note if "isn't installed" in d.sentiment_note else ""


def _insider_lines(d: Digest) -> list[str]:
    return [
        f"{i['symbol']}: bought {_money(i['buy_value'])} ({i['buyers']}), "
        f"sold {_money(i['sell_value'])} ({i['sellers']})"
        for i in d.insiders
    ]


REFRESH_HINT = "market-intel run-weekly"


def _candidates_heading(c: Candidates) -> str:
    if c.daily:
        return f"what changed at strong S&P 500 companies, prices to {_d(c.price_date)}"
    return f"from the weekly S&P 500 screen of {c.run_date.day} {c.run_date:%b}" + (
        f", top {len(c.picks)} of {c.total_saved}" if c.total_saved > len(c.picks) else ""
    )


def _d(day: dt.date) -> str:
    return f"{day.day} {day:%b}"


def _candidate_title(p: dict, n: int | None = None) -> str:
    bits = [fmt_money(p["market_cap"])] if p.get("market_cap") else []
    if p.get("sector"):
        bits.append(p["sector"])
    tags = [
        t for t, on in (("new this week", p["new"]), ("on your watchlist", p["on_watchlist"])) if on
    ]
    if "event" in p:
        return f"{n}. {p['ticker']} {p['name']}" + (f" ({', '.join(bits)})" if bits else "")
    return (
        f"{p['rank']}. {p['ticker']} {p['name']}"
        + (f" ({', '.join(bits)})" if bits else "")
        + f" · score {p['score']:.2f}"
        + (f" [{', '.join(tags)}]" if tags else "")
    )


def _candidate_notes(p: dict) -> list[str]:
    """The top reason and the top warning: enough to decide whether to read more."""
    notes = [p["event"]] if "event" in p else []
    notes += [f"+ {p['reasons'][0]}"] if p["reasons"] else []
    if p["warnings"]:
        notes.append(f"! {p['warnings'][0]}")
    return notes


def _candidates_footnote(c: Candidates) -> str:
    if c.daily:
        text = f"Also changed: {', '.join(c.more)}. " if c.more else ""
        text += f"Still top on fundamentals: {', '.join(c.leaders)}. " if c.leaders else ""
        return text + "A reason to look, not a buy signal; your watchlist is left out."
    if c.stale:
        return (
            f"This list is {c.age_days} days old. Run {REFRESH_HINT} to refresh it. "
            "A screen ranks how companies look on paper; it doesn't predict prices."
        )
    return (
        "Full reasons and warnings are in the weekly screen message. A screen ranks how "
        "companies look on paper; it doesn't predict prices."
    )


def _empty_candidates_text(c: Candidates) -> str:
    if c.daily:
        return (
            "No strong company outside your watchlist made an unusual move or climbed after "
            f"results in the last {c.window_days} trading days."
        )
    return "The last screen saved no candidates."


def _no_candidates_text(c: Candidates) -> str:
    return (
        f"No screen saved yet. Run {REFRESH_HINT} once (it fetches the S&P 500 "
        "financials from SEC and takes a few minutes) and the top picks will show here every day."
    )


def _footer(a: Analysis) -> str:
    if a.source == "claude":
        cost = "cached, no cost" if a.cached else f"cost ${a.cost_usd or 0:.3f}"
        return f"Analysis written by Claude ({a.model}, {cost}). Numbers come from the data."
    reason = f" Claude not used: {a.note}." if a.note else ""
    return f"Notes from fixed rules; quotes are verbatim from the filings.{reason}"


def _item_fields(item: Item) -> list[tuple[str, str]]:
    fields = [
        ("What", item.what),
        ("Why it may matter", item.why),
        ("Bull case", item.bull),
        ("Bear case", item.bear),
        ("Check next", item.check_next),
    ]
    return [(k, v) for k, v in fields if v]


# ------------------------------------------------------------------ plain text


def raw_data_text(d: Digest, width: int = 72) -> list[str]:
    """The reference data (numbers, sentiment, filings, insiders, candidates) as text."""
    out: list[str] = []
    out += [f"NUMBERS (last close {d.as_of or '-'})", *_table(d), _regime_line(d)]
    if d.sentiment:
        out += ["", "NEWS SENTIMENT (FinBERT, vs each stock's own baseline)"]
        out += [f"{sym:<6}{text}" for sym, text in d.sentiment]
        if d.sentiment_note:
            out += textwrap.wrap(d.sentiment_note, width)

    filings = _filing_lines(d)
    out += ["", f"FILINGS (last {d.windows.get('filings')} days, excluding Form 4)"]
    for text, url in filings or [("None.", None)]:
        out.append(text)
        if url:
            out.append(f"  {url}")
    insiders = _insider_lines(d)
    if insiders:
        out += ["", f"INSIDER OPEN-MARKET TRADES (last {d.windows.get('insiders')} days)"]
        out += insiders

    return out + candidates_text(d, width)


def candidates_text(d: Digest, width: int) -> list[str]:
    c = d.candidates
    if c is None:
        return []
    sub = textwrap.TextWrapper(width=width, initial_indent="   ", subsequent_indent="   ")
    out = ["", "NEW CANDIDATES" + (f" ({_candidates_heading(c)})" if c.run_date else "")]
    if c.run_date is None:
        out += textwrap.wrap(_no_candidates_text(c), width)
    elif not c.picks:
        out += textwrap.wrap(_empty_candidates_text(c), width)
    for n, p in enumerate(c.picks, 1):
        out += textwrap.wrap(_candidate_title(p, n), width, subsequent_indent="   ")
        for note in _candidate_notes(p):
            out += sub.wrap(note)
    if c.picks or c.daily:
        out += textwrap.wrap(_candidates_footnote(c), width)
    return out


def render_text(d: Digest, a: Analysis, width: int = 72) -> str:
    tz = d.display_tz
    local_now = d.generated_at.astimezone(tz)
    wrap = textwrap.TextWrapper(width=width)
    sub = textwrap.TextWrapper(width=width, initial_indent="   ", subsequent_indent="   ")
    out = [f"MARKET DIGEST · {local_now:%a %d %b %Y, %H:%M} {tz.key}", ""]

    warnings = d.warnings()
    if warnings:
        out.append("DATA PROBLEMS")
        for w in warnings:
            out += textwrap.wrap(w, width, initial_indent="! ", subsequent_indent="  ")
        out.append("")
    out += [f"SCORECARD (last close {d.as_of or '-'})", *_table(d), *wrap.wrap(_regime_line(d)), ""]
    out += ["TODAY IN BRIEF", *wrap.wrap(a.summary), ""]

    out.append("WHAT MATTERS")
    if not a.items:
        out.append("Nothing stands out today.")
    for n, item in enumerate(a.items, 1):
        out += textwrap.wrap(f"{n}. {item.symbol}: {item.headline}", width, subsequent_indent="   ")
        for label, text in _item_fields(item):
            out += sub.wrap(f"{label}: {text}")
        for url in item.sources:
            out.append(f"   Source: {url}")
        for label, n_ in _headline_rows(d, item.symbol):
            out += sub.wrap(
                f"{label} ({_local(n_['published_at'], tz)}, {n_['source']}): {n_['headline']}"
            )
        out.append("")
    if a.items:
        out.pop()

    if a.background:
        out += ["", "BACKGROUND"]
        for line in a.background:
            out += textwrap.wrap(line, width, initial_indent="· ", subsequent_indent="  ")

    if _sentiment_problem(d):
        out += textwrap.wrap(
            _sentiment_problem(d), width, initial_indent="· ", subsequent_indent="  "
        )
    others = other_filings(d, {url for item in a.items for url in item.sources})
    if others:
        out += ["", f"OTHER FILINGS (last {d.windows.get('filings')} days)"]
        for text, url in others:
            out += [text] + ([f"  {url}"] if url else [])
    out += candidates_text(d, width)
    out += ["", *wrap.wrap(_footer(a)), DISCLAIMER]
    return "\n".join(out)


# ------------------------------------------------------------------ Telegram HTML


def _e(text: str) -> str:
    return html.escape(text, quote=False)


def _link(label: str, url: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{_e(label)}</a>'


def _scorecard_html(d: Digest, title: str) -> str:
    return (
        f"<b>{title}</b> (last close {d.as_of or '-'})\n<pre>"
        + _e("\n".join(_table(d)))
        + "</pre>\n"
        + _e(_regime_line(d))
    )


def raw_data_html(d: Digest) -> list[str]:
    """The reference data blocks for Telegram HTML."""
    blocks: list[str] = []
    blocks.append(_scorecard_html(d, "Numbers"))
    if d.sentiment:
        blocks.append(
            "<b>News sentiment</b> (vs each stock's usual)\n"
            + "\n".join(f"<b>{_e(sym)}</b> {_e(text)}" for sym, text in d.sentiment)
            + (f"\n<i>{_e(d.sentiment_note)}</i>" if d.sentiment_note else "")
        )

    filings = _filing_lines(d)
    if filings:
        blocks.append(
            f"<b>Filings</b> (last {d.windows.get('filings')} days)\n"
            + "\n".join(_link(text, url) if url else _e(text) for text, url in filings)
        )
    insiders = _insider_lines(d)
    if insiders:
        blocks.append(
            f"<b>Insider trades</b> (last {d.windows.get('insiders')} days)\n"
            + _e("\n".join(insiders))
        )
    return blocks + candidates_html(d)


def candidates_html(d: Digest) -> list[str]:
    blocks: list[str] = []
    c = d.candidates
    if c is not None:
        if c.run_date is None:
            blocks.append(f"<b>New candidates</b>\n{_e(_no_candidates_text(c))}")
        else:
            lines = [f"<b>New candidates</b> ({_e(_candidates_heading(c))})"]
            if not c.picks:
                lines.append(_e(_empty_candidates_text(c)))
            for n, p in enumerate(c.picks, 1):
                title = _e(_candidate_title(p, n)).replace(
                    f". {_e(p['ticker'])}", f". <b>{_e(p['ticker'])}</b>", 1
                )
                lines.append(title)
                lines += [f"   {_e(n)}" for n in _candidate_notes(p)]
            if c.picks or c.daily:
                lines.append(f"<i>{_e(_candidates_footnote(c))}</i>")
            blocks.append("\n".join(lines))
    return blocks


def render_html(d: Digest, a: Analysis) -> str:
    """Telegram HTML (parse_mode=HTML). Blocks are separated by blank lines, which is
    where long digests get split into several messages."""
    tz = d.display_tz
    local_now = d.generated_at.astimezone(tz)
    blocks = [
        f"<b>Market digest</b> · {local_now:%a %d %b, %H:%M} Tbilisi"
        if tz.key == "Asia/Tbilisi"
        else f"<b>Market digest</b> · {local_now:%a %d %b, %H:%M} {_e(tz.key)}",
    ]
    warnings = d.warnings()
    if warnings:
        blocks.append("<b>⚠️ Data problems</b>\n" + "\n".join(f"• {_e(w)}" for w in warnings))
    blocks.append(_scorecard_html(d, "Scorecard"))
    blocks.append(f"<b>Today in brief</b>\n{_e(a.summary)}")

    if a.items:
        blocks.append("<b>What matters</b>")
        for n, item in enumerate(a.items, 1):
            lines = [f"<b>{n}. {_e(item.symbol)}</b>: {_e(item.headline)}"]
            lines += [f"<b>{_e(k)}:</b> {_e(v)}" for k, v in _item_fields(item)]
            if item.sources:
                links = ", ".join(_link(f"filing {i}", u) for i, u in enumerate(item.sources, 1))
                lines.append(f"<b>Source:</b> {links}")
            for kind, n_ in _headline_rows(d, item.symbol):
                label = f"{n_['headline']} ({n_['source']})"
                lines.append(
                    ("📰 " if kind == "News" else f"📰 <b>{kind}:</b> ")
                    + (_link(label, n_["url"]) if n_["url"] else _e(label))
                )
            blocks.append("\n".join(lines))
    else:
        blocks.append("<b>What matters</b>\nNothing stands out today.")

    background = a.background + [n for n in [_sentiment_problem(d)] if n]
    if background:
        blocks.append("<b>Background</b>\n" + "\n".join(f"• {_e(b)}" for b in background))
    others = other_filings(d, {url for item in a.items for url in item.sources})
    if others:
        blocks.append(
            f"<b>Other filings</b> (last {d.windows.get('filings')} days)\n"
            + "\n".join(_link(text, url) if url else _e(text) for text, url in others)
        )
    blocks += candidates_html(d)
    # Keep the footer with the last section, so a split never sends it on its own.
    blocks[-1] += f"\n\n<i>{_e(_footer(a))}\n{_e(DISCLAIMER)}</i>".replace("\n\n", "\n", 1)
    return "\n\n".join(blocks)
