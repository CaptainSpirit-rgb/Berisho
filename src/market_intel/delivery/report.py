"""The daily analytical report: Claude's read first, the numbers behind it last.

Order (one Telegram message, split into parts if long):

1. In brief: three lines (what changed, what matters, does anything need attention).
2. Portfolio as a whole: concentration first, then contribution, sectors and
   growth/defensive split, themes, how the holdings move together, which watchlist names
   would add the same risk.
3. Decision desk: every stock's stance next to its past year vs the S&P 500, and what to
   check, most urgent first. It compares and prioritizes; it never says buy or trim.
4. Market: S&P 500 and Nasdaq 100 today and over 5 days, plus the regime, so a stock's
   move can be read as stock-specific or market-wide.
5. Your holdings: share price and what your money is worth, each position against the
   reason you bought it (strengthening, intact, weakening, broken, insufficient
   evidence), with the evidence.
6. One card per stock (holdings first, then by significance): stance | confidence,
   price line, data freshness, what moved and why, reasons tagged Critical / High /
   Moderate / Low, bull/bear, what to watch next and a "what would change the view"
   table, with numbered sources.
7. Also in the data: only what the cards don't say (news sentiment, filings no card
   links to, fresh screener candidates), folded up in Telegram. ``raw_data: full`` puts
   the digest's whole reference block there instead.

In Telegram the ``short`` version goes out (about two messages: the desk, then per stock the
move and why it matters, and for the stock in depth what would change the view), followed by
the full report as a file.

Each fact appears once. Sources are short named links after the claim ("KO 10-Q"). The
console version is Markdown: bold labels, and the addresses in one list at the end.

Everything Claude wrote has passed the validator (citations, copied numbers, no position
sizing). The fallback when Claude can't run is the classic digest (``render.py``).
"""

from __future__ import annotations

import datetime as dt
import html
import re
from typing import Any

from market_intel.delivery import render as digest_render
from market_intel.delivery.digest import Digest, TickerRow
from market_intel.delivery.research import STANCE_LABELS, _day, _money, _Out, _pct, clip

FOOTER = (
    "Claude explains and flags; you decide. Decision support, not financial advice. "
    "Position sizing is your call."
)
YAHOO_NOTE = "Prices and earnings dates are from Yahoo."
PAGE_FILE = "report.html"
SHORT_REASONS = {"full": 3, "light": 2}
DIVIDER = "➖➖➖➖➖➖➖➖"
THESIS_ICON = {
    "strengthening": "🟢",
    "intact": "🟢",
    "weakening": "🟡",
    "broken": "🔴",
    "insufficient_evidence": "⚪",
    "no_thesis": "⚪",
}
SIGNIFICANCE_LABEL = {"critical": "Critical", "high": "High", "moderate": "Moderate", "low": "Low"}


class _ReportOut(_Out):
    """Telegram HTML, or Markdown for the console with the link addresses at the end."""

    def __init__(self, as_html: bool) -> None:
        super().__init__(as_html)
        self.refs: dict[str, str] = {}  # link name -> address
        self.cited: set[str] = set()
        self.bullet = "• " if as_html else "- "

    def bold(self, s: Any) -> str:
        return super().bold(s) if self.html else f"**{s}**"

    def italic(self, s: Any) -> str:
        return f"<i>{self.esc(s)}</i>" if self.html else f"_{s}_"

    def link(self, text: str, url: str | None) -> str:
        if not url:
            return self.esc(text)
        self.cited.add(url)
        if self.html:
            return f'<a href="{html.escape(url)}">{self.esc(text)}</a>'
        name, n = text, 1
        while self.refs.get(name, url) != url:  # same name, another document
            n += 1
            name = f"{text} {n}"
        self.refs[name] = url
        return f"[{name}]"

    def cite(self, ids: list[str], srcs: dict[str, Any]) -> str:
        """The sources of a claim as short links: " (KO 10-Q, Reuters)". Prices, dates and
        the portfolio have no page to link to; the footer says where they come from."""
        if any(i.startswith("insiders:") for i in ids):  # stands for every Form 4
            ids = [i for i in ids if not i.startswith("form4:")]
        links: dict[str, str] = {}
        for sid in ids:
            name = source_name(sid, srcs.get(sid) or {})
            url = (srcs.get(sid) or {}).get("url")
            if name and (url or name) not in links:
                links[url or name] = self.link(name, url)
        return f" ({', '.join(links.values())})" if links else ""

    def text(self) -> str:
        lines = list(self.lines)
        if not self.html:  # two spaces keep a line break when the Markdown is rendered
            for i in range(len(lines) - 1):
                if lines[i] and lines[i + 1] and not lines[i + 1].startswith("- "):
                    lines[i] += "  "
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def source_name(sid: str, s: dict[str, Any]) -> str | None:
    """A short name for a source: "KO 10-Q", "JPM 8-K, 15 Dec", "Reuters"."""
    kind, label = s.get("type"), str(s.get("label") or sid)
    sym = label.split(" ", 1)[0]
    if kind in ("prices", "calendar", "portfolio"):
        return None
    if kind == "financials":
        form = re.search(r"from (10-[QK](?:/A)?) filed", label)
        return f"{sym} {form.group(1)}" if form else f"{sym} financials"
    if kind == "filing":
        m = re.match(r"(.+) filed (\d{4}-\d{2}-\d{2})$", label)
        return f"{m.group(1)}, {_short_day(m.group(2))}" if m else clip(label, 60)
    if kind == "insider_trade":
        return f"{sym} Form 4, {_short_day(s.get('date'))}"
    if kind == "insider_summary":
        return f"{sym} Form 4s"
    if kind == "headline":
        return clip(label.split(": ", 1)[0], 40)
    return clip(label, 60)


def market_line(market: dict[str, Any] | None, day: str = "today") -> str:
    """Deterministic one-liner from the manifest's market block (always correct numbers).
    ``day`` says when the one-day moves happened."""
    if not market:
        return "Market data unavailable."
    parts = []
    for i in market.get("indexes") or []:
        if i.get("change_1d_pct") is None:
            parts.append(f"{i['name']}: no prices yet")
            continue
        parts.append(
            f"{i['name']} {_pct(i['change_1d_pct'])} {day}, {_pct(i.get('change_5d_pct'))} 5d"
        )
    r = market.get("regime") or {}
    if r.get("regime") and r["regime"] != "unknown":
        parts.append(f"regime {r.get('summary') or r['regime'].upper()}")
    return " · ".join(parts)


def _price_line(row: TickerRow | None, market: dict[str, Any] | None, d: Digest) -> str:
    if row is None or row.close is None:
        return "no price data"
    late = d.as_of and row.trade_date and row.trade_date < d.as_of
    old = row.trade_date and (late or d.missing_close())
    when = f"on {row.trade_date.day} {row.trade_date:%b}" if old else "today"
    line = f"{row.close:.2f} {_pct(row.change_1d_pct)} {when}, {_pct(row.change_5d_pct)} 5d"
    first = next(
        (i for i in (market or {}).get("indexes") or [] if i.get("change_1d_pct") is not None),
        None,
    )
    if first and not late:
        line += f" (market {_pct(first['change_1d_pct'])})"
    if row.volume_ratio is not None:
        line += f" · volume {row.volume_ratio:.1f}x usual"
    return line


def _brief(out: _ReportOut, final: dict[str, Any]) -> None:
    b = final.get("brief") or {}
    matters, attention = b.get("matters"), b.get("attention")
    lines = [("What changed", b.get("changed"))]
    tickers = [it["ticker"] for it in final.get("items") or []]

    def named(text: str | None) -> set[str]:
        return {t for t in tickers if re.search(rf"\b{re.escape(t)}\b", text or "")}

    if matters and named(attention) and named(attention) <= named(matters):
        # Attention on the stock "what matters" is about: the same story, told once.
        lines.append(("What matters, and needs your attention", matters))
    else:
        lines += [("What matters", matters), ("Needs your attention", attention)]
    lines = [(k, v) for k, v in lines if v]
    out.add(out.bold("In brief"))
    if lines:
        for k, v in lines:
            out.add(f"{out.bullet}{out.bold(k + ':')} {out.esc(v)}")
    elif final.get("summary"):
        out.add(out.esc(final["summary"]))
    out.add()


def _market(
    out: _ReportOut, final: dict[str, Any], market: dict[str, Any] | None, day: str
) -> None:
    out.add(out.bold("🌍 Market") + " " + out.esc(market_line(market, day)))
    mc = final.get("market_context")
    if mc and mc.get("text"):
        figures = set(re.findall(r"\d+\.\d+", mc["text"]))
        if not figures or not figures <= set(re.findall(r"\d+\.\d+", market_line(market))):
            out.add(out.esc(mc["text"]) + out.cite(mc["source_ids"], mc.get("_sources") or {}))
    out.add()


def _sources_line(out: _Out, numbers: dict[str, int], srcs: dict[str, Any]) -> None:
    if not numbers:
        return
    refs = []
    for sid, n in numbers.items():
        s = srcs.get(sid) or {}
        refs.append(f"[{n}] " + out.link(clip(s.get("label", sid)), s.get("url")))
    out.add(("<i>Sources:</i> " if out.html else "Sources: ") + " · ".join(refs))


def _position(out: _ReportOut, p: dict[str, Any], tc: dict[str, Any], name: bool = False) -> None:
    """What a position is worth, and how Luka's reason for owning it holds up."""
    if "value_usd" in p:
        # Share price and position value side by side, labelled, so $6.91 (what your
        # $5 is worth) can't be read as the share price ($97.40).
        perf = f"{_money(p.get('last_close'))}/share · " if name else ""
        perf += (
            f"your {_money(p.get('invested_usd'))} → "
            f"{_money(p['value_usd'])} ({_pct(p.get('return_pct'))} since "
            f"{_day(p['buy_date'])}"
        )
        if p.get("benchmark_return_pct") is not None:
            perf += f"; S&P 500 {_pct(p['benchmark_return_pct'])}"
        perf += ")"
    else:
        perf = p.get("note", "no price data")
    status = tc.get("status")
    icon = THESIS_ICON.get(status or "", "❔")
    label = (status or "not checked today").replace("_", " ").upper()
    if name:
        out.add(f"{icon} {out.bold(p['symbol'])} {out.esc(perf)}")
    else:
        out.add(out.esc(perf[0].upper() + perf[1:]))
    thesis = tc.get("thesis") or p.get("thesis")
    line = f'Your reason: "{thesis}" → {label}' if thesis else f"→ {label}"
    out.add(out.esc(line if name else f"{icon} {line}"))


def _holdings(out: _ReportOut, final: dict[str, Any], portfolio: dict[str, Any] | None) -> None:
    positions = (portfolio or {}).get("positions") or []
    if not positions:
        return
    items = {it["ticker"]: it for it in final.get("items") or []}
    out.add(out.bold("💼 Your holdings: thesis check"))
    for p in positions:
        sym = p["symbol"]
        tc = (items.get(sym) or {}).get("thesis_check") or {}
        _position(out, p, tc, name=True)
        for c in (tc.get("evidence") or [])[:2]:
            out.add(out.bullet + out.esc(c["text"]))
        out.add()
    out.add()


def portfolio_lines(portfolio: dict[str, Any] | None) -> list[str]:
    """Deterministic portfolio view: contribution, sectors and style, themes, how the
    holdings move together, and which watchlist names would add more of the same risk."""
    ex = (portfolio or {}).get("exposure")
    if not ex:
        return []
    top, n = ex["largest_position"], len(ex["holdings"])
    sector, share = next(iter(ex["by_sector_pct"].items()))
    line = f"Concentration: {top['symbol']} is {top['share_pct']:.0f}% of your money"
    line += f" ({n} holdings)" if n > 1 else " (your only holding)"
    if n > 1 and sector != "Unknown":
        line += f"; biggest sector {sector} {share:.0f}%"
    lines = [line]
    contrib = [
        f"{h['symbol']} {h['contribution_pts']:+.1f} pts"
        for h in ex["holdings"]
        if h.get("contribution_pts") is not None
    ]
    if portfolio.get("total_value_usd") is not None:
        lines.append(
            f"Worth {_money(portfolio['total_value_usd'])} "
            f"({_pct(portfolio.get('total_return_pct'))})"
            + (f": {', '.join(contrib)}" if contrib else "")
        )
    style = {h["sector"]: h["style"] for h in ex["holdings"]}
    lines.append(
        "Sectors: "
        + " · ".join(f"{k} {v:.0f}% ({style.get(k, '?')})" for k, v in ex["by_sector_pct"].items())
    )
    lines.append("Style: " + " · ".join(f"{k} {v:.0f}%" for k, v in ex["by_style_pct"].items()))
    for t in ex.get("themes") or []:
        lines.append(f"{t['theme']}: {t['share_pct']:.0f}% ({', '.join(t['holdings'])})")
    corr = [f"{c['pair']} {c['correlation']:.2f}" for c in ex.get("correlations") or []]
    mkt = [
        f"{h['symbol']} {h['correlation_with_market']:.2f}"
        for h in ex["holdings"]
        if h.get("correlation_with_market") is not None
    ]
    if corr or mkt:
        parts = []
        if corr:
            parts.append("together " + ", ".join(corr))
        if mkt:
            parts.append("with S&P 500 " + ", ".join(mkt))
        lines.append(f"Move together ({ex['correlation_window_days']}d): " + "; ".join(parts))
    same = [w for w in ex.get("watchlist_vs_holdings") or [] if w["same_kind_of_risk"]]
    new = [w for w in ex.get("watchlist_vs_holdings") or [] if not w["same_kind_of_risk"]]
    if same:
        lines.append(
            "Watchlist, more of the same risk: "
            + ", ".join(
                f"{w['symbol']} (like {o['holding']}: {', '.join(o['why'])})"
                for w in same
                for o in w["overlaps"][:1]
            )
        )
    if new:
        lines.append("Watchlist, little overlap: " + ", ".join(w["symbol"] for w in new))
    return lines


def _portfolio(
    out: _ReportOut, final: dict[str, Any], portfolio: dict[str, Any] | None, short: bool = False
) -> None:
    lines = portfolio_lines(portfolio)
    note = final.get("portfolio_note")
    if short:  # the sectors, themes and correlations barely change from day to day
        lines, note = lines[:2], None
    if not lines and not note:
        return
    out.add(out.bold("🧩 Portfolio as a whole"))
    for line in lines:
        label, colon, rest = line.partition(": ")
        out.add(f"{out.bold(label + ':')} {out.esc(rest)}" if colon else out.esc(line))
    if note:
        out.add(out.esc(note))
    out.add()


VIEW = {"hold": "HOLD", "review": "REVIEW", "watch": "WATCH"}


def desk_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Most urgent first: a view or thesis in doubt, then significance, then holdings."""
    sig = {"critical": 0, "high": 1, "moderate": 2, "low": 3}

    def doubt(i: dict[str, Any]) -> bool:
        thesis = (i.get("thesis_check") or {}).get("status")
        return i.get("stance") == "review" or thesis in ("weakening", "broken")

    return sorted(
        items,
        key=lambda i: (
            not doubt(i),
            sig.get(i.get("significance") or "low", 3),
            not i.get("held"),
            i.get("depth") != "full",
        ),
    )


def _desk(out: _ReportOut, final: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Every stock next to the alternative of owning the index, then what to check."""
    items = desk_order(final.get("items") or [])
    if not items:
        return
    past = {t["symbol"]: t.get("past_year_vs_index") for t in manifest.get("tickers") or []}
    known = [p for p in past.values() if p]
    longest = max(known, key=lambda p: p["trading_days"]) if known else None
    span = f"{longest['months']}m" if longest else "12m"

    def row(name, view, ret="-", rel="-", fall="-") -> str:
        return f"{name:<8}{view:<8}{ret:>6}{rel:>7}{fall:>6}".rstrip()

    table, shorter = [row("", "View", span, "vs S&P", "Fall")], []
    for it in items:
        sym, p = it["ticker"], past.get(it["ticker"])
        view = VIEW.get(it.get("stance") or "", "no view")
        if not p:
            table.append(row(sym, view))
            continue
        if p["months"] < longest["months"]:
            shorter.append(f"{sym} {p['months']}m")
        table.append(
            row(
                sym,
                view,
                f"{p['return_pct']:+.0f}%",
                f"{p['vs_index_pts']:+.0f}",
                f"{p['largest_fall_pct']:.0f}%",
            )
        )
    if longest:
        ret, fall = longest["index_return_pct"], longest["index_largest_fall_pct"]
        table.append(row("S&P 500", "-", f"{ret:+.0f}%", "-", f"{fall:.0f}%"))
    body = "\n".join(table)
    out.add(out.bold("🧭 Decision desk"))
    out.add(f"<pre>{out.esc(body)}</pre>" if out.html else f"```\n{body}\n```")
    note = "vs S&P = points ahead of or behind the index. Fall = largest drop from a high. "
    note += f"Shorter history: {', '.join(shorter)}. " if shorter else ""
    out.add(out.italic(note + "Price only; past returns don't say which does better next."))
    checks = []
    for it in items:
        newer = ((it.get("data_freshness") or {}).get("financials") or {}).get("newer_report")
        check = it.get("next_check") or next(iter(it.get("watch_next") or []), None)
        if newer:
            text = f"the {newer['form']} filed {_short_day(newer['filed'])} isn't in the numbers"
            line = out.esc(text + " yet; no view until it is")
        elif check:
            cite = out.cite(check["source_ids"], it.get("_sources") or {})
            line = out.esc(check["text"]) + cite
        else:
            continue
        checks.append(f"{len(checks) + 1}. {out.bold(it['ticker'] + ':')} {line}")
    if checks:
        out.add()
        out.add(out.bold("Check next, most urgent first"))
        for line in checks:
            out.add(line)
    out.add()


def _short_day(s: str | None) -> str:
    try:
        d = dt.date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return "?"
    return f"{d.day} {d:%b}"


def freshness_line(f: dict[str, Any] | None, capped: str | None = None) -> str | None:
    """'Data: prices 27 Nov · financials to 2 Oct (56d, fresh) · news 28 Nov'."""
    if not f:
        return None
    p, fin = f.get("prices") or {}, f.get("financials") or {}
    parts = []
    if p.get("status") == "missing":
        parts.append("no prices")
    else:
        late = " (behind)" if p.get("status") == "behind" else ""
        parts.append(f"prices {_short_day(p.get('last_close_date'))}{late}")
    if fin.get("status") == "missing":
        parts.append("no SEC financials")
    elif not fin.get("period_end"):  # a report was filed, but no numbers are loaded
        parts.append("no SEC financials (outdated)")
    else:
        parts.append(
            f"financials to {_short_day(fin.get('period_end'))} "
            f"({fin.get('age_days')}d, {fin.get('status')})"
        )
    if f.get("latest_headline"):
        parts.append(f"news {_short_day(f['latest_headline'])}")
    line = "Data: " + " · ".join(parts)
    if capped:
        line += f" → confidence capped ({capped})"
    return line


def insider_line(ins: dict[str, Any] | None) -> str | None:
    """'5 sold $25.6M since 22 Sep (4 outside a 10b5-1 plan, all 5 only shares from options
    they had just exercised); nobody bought'. Always from the data."""
    if not ins or not (ins.get("sellers") or ins.get("open_market_buyers")):
        return None

    def money(v: float | None) -> str:
        v = v or 0.0
        return f"${v / 1e6:,.1f}M" if v >= 1e6 else f"${v:,.0f}"

    n, buyers = ins.get("sellers") or 0, ins.get("open_market_buyers") or 0
    since = f" since {_short_day(ins.get('window_days_from'))}"
    if not n:
        return f"{buyers} bought {money(ins.get('buy_value_usd'))}{since}; nobody sold"
    plans = ins.get("sellers_by_10b5_1_plan") or {}
    off_plan = (plans.get("none") or 0) + (plans.get("some") or 0)
    options = ins.get("sellers_only_selling_exercised_options") or 0
    notes = []
    if off_plan:
        notes.append(f"{off_plan} outside a 10b5-1 plan")
    elif plans.get("all") == n:
        notes.append("all under 10b5-1 plans")
    if options:
        who = "all" if options == n else str(options)
        notes.append(f"{who} only sold shares from options just exercised")
    line = f"{n} sold {money(ins.get('sell_value_usd'))}{since}"
    line += f" ({', '.join(notes)})" if notes else ""
    bought = f"{buyers} bought {money(ins.get('buy_value_usd'))}" if buyers else "nobody bought"
    return f"{line}; {bought}"


def _card(out: _ReportOut, it: dict[str, Any], d: Digest, market: dict[str, Any] | None) -> None:
    """One stock. Sections are separated by blank lines, which is also where Telegram
    messages are split, so a long card is never cut inside a section."""
    srcs = it.get("_sources") or {}
    stance = it.get("stance")
    if stance == "insufficient_evidence":
        stance = None
    row = next((r for r in d.rows if r.symbol == it["ticker"]), None)
    head = f"{it['ticker']} · {STANCE_LABELS.get(stance or 'insufficient_evidence')}"
    detail = f"{it.get('confidence', '?')} confidence"
    if it.get("horizon") and stance:
        detail += f", {it['horizon']}"
    if it.get("held"):
        detail += ", you own it"
    sig = it.get("significance")
    if sig in ("critical", "high"):
        detail += f" · {SIGNIFICANCE_LABEL[sig]}"
    if out.html:
        out.add(DIVIDER)
    else:
        out.add("---")
        out.add()
    out.add(f"{out.bold(head)} | {out.esc(detail)}")
    out.add(out.esc(_price_line(row, market, d)))
    fresh = freshness_line(it.get("data_freshness"), it.get("confidence_capped"))
    if fresh:
        out.add(out.italic(fresh))
    if it.get("headline"):
        out.add()
        out.add(out.italic(it["headline"]))
    move = it.get("move")
    out.add()
    if move:
        out.add(
            out.bold("Move:") + " " + out.esc(move["text"]) + out.cite(move["source_ids"], srcs)
        )
    elif it.get("what_happened"):
        out.add(out.esc(it["what_happened"]))

    def bullets(title: str, claims: list[dict[str, Any]], tag: bool = False) -> None:
        if not claims:
            return
        out.add()
        out.add(out.bold(title + ":"))
        for c in claims:
            label = SIGNIFICANCE_LABEL.get(c.get("significance", "")) if tag else None
            tagged = out.bold(label + ":") + " " if label in ("Critical", "High") else ""
            out.add(out.bullet + tagged + out.esc(c["text"]) + out.cite(c["source_ids"], srcs))

    bullets("Why it matters", it.get("reasons") or [], tag=True)
    trend = it.get("trend")
    if trend:
        out.add()
        out.add(
            out.bold("Trend:") + " " + out.esc(trend["text"]) + out.cite(trend["source_ids"], srcs)
        )
    insiders = insider_line(it.get("insiders"))
    if insiders:
        ins = it["insiders"]
        out.add()
        out.add(
            out.bold("Insiders:")
            + " "
            + out.esc(insiders)
            + (f" ({out.link(it['ticker'] + ' Form 4s', ins['url'])})" if ins.get("url") else "")
        )
    bullets("Bull case", it.get("bull") or [])
    bullets("Bear case", it.get("bear") or [])
    bullets("Watch next", it.get("watch_next") or [])
    if not it.get("watch_next") and it.get("check_next"):
        out.add()
        out.add(out.bold("Watch next:") + " " + out.esc(it["check_next"]))
    rows = it.get("change_view") or []
    if rows:
        out.add()
        out.add(out.bold("What would change the view:"))
        for r in rows:
            now = f" ({r['current']})" if r.get("current") else ""
            out.add(
                out.bullet
                + out.esc(f"{r['evidence']}{now} → {r['changes_if']}")
                + out.cite(r["source_ids"], srcs)
            )
    elif it.get("change_view_if"):
        out.add()
        out.add(out.bold("Would change the view:") + " " + out.esc(it["change_view_if"]))
    if not stance and it.get("stance_withheld_reason") and it.get("depth") == "full":
        out.add()
        out.add(
            out.bold("Why insufficient evidence:") + " " + out.esc(it["stance_withheld_reason"])
        )
    for dis in it.get("disagreements") or []:
        if not dis.get("resolved"):
            out.add()
            out.add(
                out.bold("⚖ Open question:")
                + out.esc(f" {dis.get('topic', '')}: {dis.get('views', '')}")
            )
    if it.get("missing_data"):
        out.add()
        gaps = "; ".join(str(m).rstrip(". ") for m in it["missing_data"])
        out.add(out.bold("Missing data:") + " " + out.esc(gaps + "."))
    out.add()


def _short_card(
    out: _ReportOut,
    it: dict[str, Any],
    d: Digest,
    market: dict[str, Any] | None,
    portfolio: dict[str, Any] | None,
) -> None:
    """One stock on a phone screen: where it stands, why it moved and the main reasons.
    What to check is in the decision desk; bull and bear cases etc. are in the file."""
    srcs = it.get("_sources") or {}
    stance = it.get("stance") or "insufficient_evidence"
    row = next((r for r in d.rows if r.symbol == it["ticker"]), None)
    detail = f"{it.get('confidence', '?')} confidence"
    if it.get("significance") in ("critical", "high"):
        detail += f" · {SIGNIFICANCE_LABEL[it['significance']]}"
    out.add(DIVIDER if out.html else "---")
    if not out.html:
        out.add()
    out.add(f"{out.bold(it['ticker'] + ' · ' + STANCE_LABELS.get(stance, stance))} | {detail}")
    out.add(out.esc(_price_line(row, market, d)))
    f = it.get("data_freshness") or {}
    if f.get("overall", "fresh") != "fresh" or it.get("confidence_capped"):
        out.add(out.italic(freshness_line(f, it.get("confidence_capped")) or ""))
    p = next(
        (p for p in (portfolio or {}).get("positions") or [] if p["symbol"] == it["ticker"]), {}
    )
    if p:
        _position(out, p, it.get("thesis_check") or {})
    if stance == "insufficient_evidence" and it.get("stance_withheld_reason"):
        out.add(out.bold("Why no view:") + " " + out.esc(it["stance_withheld_reason"]))
    out.add()
    move = it.get("move")
    if move:
        cite = out.cite(move["source_ids"], srcs)
        out.add(out.bold("Move:") + " " + out.esc(move["text"]) + cite)
    elif it.get("what_happened") or it.get("headline"):
        out.add(out.esc(it.get("what_happened") or it["headline"]))
    claims = (it.get("reasons") or [])[: SHORT_REASONS.get(it.get("depth") or "light", 2)]
    if claims:
        out.add(out.bold("Why it matters:"))
    for c in claims:
        out.add(out.bullet + out.esc(c["text"]) + out.cite(c["source_ids"], srcs))
    ins = it.get("insiders") or {}
    # Routine selling (option pay-outs, scheduled plans) is only in the full report.
    plans = ins.get("sellers_by_10b5_1_plan") or {}
    routine = max(ins.get("sellers_only_selling_exercised_options") or 0, plans.get("all") or 0)
    told = any(i.startswith(("insiders:", "form4:")) for c in claims for i in c["source_ids"])
    if not told and (ins.get("open_market_buyers") or (ins.get("sellers") or 0) > routine):
        out.add(out.bold("Insiders:") + " " + out.esc(insider_line(ins) or ""))
    # On a light card this repeats the desk's "check next".
    for r in (it.get("change_view") or [])[:1] if it.get("depth") == "full" else []:
        text = f"{r['evidence']} → {r['changes_if']}"
        out.add(out.bold("Would change the view:") + " " + out.esc(text))
    out.add()


def _also_in_data(out: _ReportOut, d: Digest, short: bool = False) -> None:
    """What the report above doesn't say: sentiment (not in the short version), filings
    nobody linked to, and the new candidates while they are fresh."""
    groups: list[list[str]] = []
    if d.sentiment and not short:
        lines = [out.bold("News sentiment") + out.esc(" (FinBERT, vs each stock's usual)")]
        lines += [out.bullet + out.bold(sym) + " " + out.esc(text) for sym, text in d.sentiment]
        groups.append(lines)
    others = digest_render.other_filings(d, out.cited)
    if others:
        lines = [out.bold("Other filings") + f" (last {d.windows.get('filings')} days)"]
        lines += [out.bullet + out.link(text, url) for text, url in others]
        groups.append(lines)
    c = d.candidates
    if c is not None and (c.run_date is None or c.stale):
        if c.daily:
            text = f" not refreshed for {c.age_days} days, so left out (see the run log)."
        else:
            when = f"is {c.age_days} days old" if c.run_date else "hasn't run yet"
            text = f" the weekly screen {when}. Run {digest_render.REFRESH_HINT} to refresh it."
        groups.append([out.bold("New candidates:") + text])
    elif c is not None and (c.picks or c.daily):
        if out.html:
            groups.append(digest_render.candidates_html(d)[0].split("\n"))
        else:
            head, *rest = [x for x in digest_render.candidates_text(d, 10_000) if x]
            groups.append([out.bold(head.capitalize()), *rest])
    if not groups:
        return
    out.add(DIVIDER if out.html else "---")
    if not out.html:
        out.add()
    out.add(out.bold("📎 Also in the data"))
    for lines in groups:
        if out.html:  # folded until tapped
            out.add("<blockquote expandable>" + "\n".join(lines) + "</blockquote>")
        else:
            out.add()
            for line in lines:
                out.add(line)
    out.add()


def render(
    final: dict[str, Any],
    manifest: dict[str, Any],
    d: Digest,
    as_html: bool,
    raw_data: str = "bottom",
    short: bool = False,
) -> str:
    out = _ReportOut(as_html)
    tz = d.display_tz
    local = d.generated_at.astimezone(tz)
    where = "Tbilisi" if tz.key == "Asia/Tbilisi" else tz.key
    out.add(
        out.bold(f"📊 Daily report · {local:%a %d %b}, {local:%H:%M} {where}")
        + out.esc(f" (prices to {_day(manifest.get('data_as_of'))})")
    )
    warnings = d.warnings()
    if warnings:
        out.add(out.bold("⚠️ Data problems"))
        for w in warnings:
            out.add(out.bullet + out.esc(w))
    out.add()
    _brief(out, final)
    market = manifest.get("market")
    _portfolio(out, final, manifest.get("portfolio"), short)
    _desk(out, final, manifest)
    old = d.as_of if d.missing_close() else None
    _market(out, final, market, f"on {old.day} {old:%b}" if old else "today")
    if not short:  # the short cards carry the thesis check themselves
        _holdings(out, final, manifest.get("portfolio"))
    sig_rank = {"critical": 0, "high": 1, "moderate": 2, "low": 3}
    items = sorted(
        final.get("items") or [],
        key=lambda i: (
            not i.get("held"),
            sig_rank.get(i.get("significance") or "low", 3),
            i.get("depth") != "full",
        ),
    )
    out.add(out.bold("📌 Stock by stock"))
    out.add()
    for it in items:
        if short:
            _short_card(out, it, d, market, manifest.get("portfolio"))
        else:
            _card(out, it, d, market)
    v = final.get("validation") or {}
    check = (
        f"Checked: {v.get('claims_total', 0)} claims, {v.get('claims_removed', 0)} removed as "
        f"unsupported; {v.get('stances_withheld', 0)} stance(s) withheld."
        if v
        else ""
    )
    if raw_data == "bottom":
        _also_in_data(out, d, short)
    text = out.text()
    if raw_data == "full" and not short:
        if as_html:
            raw = "\n\n".join(["<b>📎 Raw data</b>", *digest_render.raw_data_html(d)])
        else:
            raw = "\n".join(["RAW DATA", *digest_render.raw_data_text(d)])
        text += "\n\n" + raw
    more = "Everything else, with bull and bear cases: the full report, attached." if short else ""
    tail = " ".join(x for x in (more, check, YAHOO_NOTE, FOOTER) if x)
    # Footer on the last block's line group, so a split never sends it on its own.
    text += f"\n<i>{out.esc(tail)}</i>" if as_html else f"\n\n{tail}"
    if out.refs and not as_html:
        text += "\n\n**Links**\n\n" + "\n".join(f"[{k}]: {v}" for k, v in out.refs.items())
    return text.strip() + "\n"


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 44rem; margin: 0 auto; padding: 1rem;
  white-space: pre-wrap; overflow-wrap: anywhere; }}
pre {{ overflow-x: auto; font-size: 13px; }}
blockquote {{ margin: 0; }}
</style></head><body>{body}</body></html>
"""


def render_page(
    final: dict[str, Any], manifest: dict[str, Any], d: Digest, raw_data: str = "bottom"
) -> str:
    """The full report as a web page that opens on a phone, from the same Telegram HTML."""
    body = render(final, manifest, d, as_html=True, raw_data=raw_data)
    body = body.replace("<blockquote expandable>", "<blockquote>")
    return PAGE.format(title=f"Daily report {manifest.get('run_date', '')}", body=body)
