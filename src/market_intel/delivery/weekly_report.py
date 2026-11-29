"""The Sunday deep dive, laid out for Telegram (HTML) and the console.

Order: summary, the market's week, the week per stock (a narrow table, always from the
data), Luka's holdings against their thesis, the week's trends, how past calls did
(Claude's review plus the scorecard numbers), candidates, and what to watch next week.
Without a Claude report (Claude Code unavailable, usage limit) the numeric parts still
go out, with the reason.
"""

from __future__ import annotations

from typing import Any

from market_intel.delivery.report import FOOTER, THESIS_ICON, _sources_line, market_line
from market_intel.delivery.research import _cite, _day, _Out, _pct


def _week_table(packet: dict[str, Any]) -> list[str]:
    lines = [f"{'':<6}{'5D':>7}{'1M':>7}{'vsMKT':>7}{'vs200':>7}"]
    for s in packet["stocks"]:
        p = s.get("price") or {}
        if not p:
            lines.append(f"{s['ticker']:<6}  no prices")
            continue
        vs = (s.get("vs_market") or {}).get("vs_index_1m_pts")
        vs_txt = f"{vs:+.1f}" if vs is not None else "-"
        lines.append(
            f"{s['ticker'] + ('*' if s['held'] else ''):<6}{_pct(p.get('change_5d_pct')):>7}"
            f"{_pct(p.get('change_1m_pct')):>7}{vs_txt:>7}{_pct(p.get('pct_vs_sma_200')):>7}"
        )
    return lines


def _scorecard_lines(score: dict[str, Any]) -> list[str]:
    rows = score.get("by_stance") or []
    if not rows:
        return ["No stances given yet, so nothing to score."]
    out = []
    for r in rows:
        avg = (
            f", avg {r['avg_excess_pts']:+.1f} pts vs S&P 500"
            if r["avg_excess_pts"] is not None
            else ""
        )
        right = (
            f", {r['right']} of {r['scored']} right"
            if r["scored"]
            else ", none old enough to score"
        )
        out.append(f"{r['stance'].replace('_', ' ')}: {r['calls']} call(s){right}{avg}")
    return out


def render(
    packet: dict[str, Any], report: dict[str, Any] | None, as_html: bool, reason: str = ""
) -> str:
    out = _Out(as_html)
    numbers: dict[str, int] = {}
    srcs = (report or {}).get("_sources") or {}

    def claim(c: dict[str, Any], prefix: str = "• ") -> str:
        return out.esc(f"{prefix}{c['text']}") + _cite(c["source_ids"], numbers)

    out.add(out.bold(f"🗓 Weekly deep dive · week to {_day(packet['week_ending'])}"))
    if report is None:
        out.add(out.esc(f"Claude's weekly analysis isn't available ({reason}); numbers only."))
    elif report.get("summary"):
        out.add(out.esc(report["summary"]))
    out.add()

    out.add(out.bold("🌍 Market") + " " + out.esc(market_line(packet["market"])))
    sectors = packet["market"].get("sector_funds") or []
    if sectors:
        out.add(
            out.esc(
                "Sectors 5d: "
                + ", ".join(f"{s['symbol']} {_pct(s['change_5d_pct'])}" for s in sectors)
            )
        )
    if report and report.get("market_week"):
        out.add(claim(report["market_week"], ""))
    out.add()

    table = "\n".join(_week_table(packet))
    out.add(
        out.bold("📈 The week per stock")
        + out.esc(" (* = you own it; vsMKT = 1-month pts vs S&P 500)")
    )
    out.add(f"<pre>{out.esc(table)}</pre>" if as_html else table)
    out.add()

    if report and report.get("holdings"):
        out.add(out.bold("💼 Your holdings: thesis check"))
        for h in report["holdings"]:
            status = (h.get("status") or "unclear").replace("_", " ").upper()
            icon = THESIS_ICON.get(h.get("status") or "", "❔")
            reason_txt = f' "{h["thesis"]}" →' if h.get("thesis") else " →"
            out.add(f"{icon} {out.bold(h['ticker'])}{out.esc(reason_txt)} {out.esc(status)}")
            out.add(claim(h, "   "))
        out.add()
    if report and report.get("trends"):
        out.add(out.bold("🔭 Trends this week"))
        for c in report["trends"]:
            out.add(claim(c))
        out.add()

    out.add(
        out.bold("🎯 How past calls did")
        + out.esc(f" (last {packet['scorecard']['window_days']} days)")
    )
    for c in (report or {}).get("calls_review") or []:
        out.add(claim(c))
    for line in _scorecard_lines(packet["scorecard"]):
        out.add(out.esc(f"· {line}"))
    out.add()

    if report and report.get("candidates"):
        out.add(out.bold("🧭 Worth a look"))
        for c in report["candidates"]:
            out.add(out.bold(c["ticker"]) + " " + claim(c, ""))
            if c.get("check_next"):
                out.add(out.esc(f"   Check next: {c['check_next']}"))
        out.add()

    nxt = (report or {}).get("next_week") or []
    ups = packet.get("upcoming_earnings") or []
    if nxt or ups:
        out.add(out.bold("👀 Next week"))
        for c in nxt:
            out.add(claim(c))
        if not nxt:
            for u in ups:
                out.add(out.esc(f"• {u['ticker']} earnings expected {_day(u['earnings_date'])}"))
        out.add()

    _sources_line(out, numbers, srcs)
    v = (report or {}).get("validation") or {}
    tail = FOOTER
    if v:
        tail = (
            f"Checked: {v.get('claims_total', 0)} claims, {v.get('claims_removed', 0)} "
            f"removed as unsupported. "
        ) + FOOTER
    text = "\n".join(out.lines).strip()
    text += f"\n<i>{out.esc(tail)}</i>" if as_html else f"\n\n{tail}"
    return text + "\n"
