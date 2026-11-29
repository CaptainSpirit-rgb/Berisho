"""The daily analytical report: Claude's read first, the numbers behind it last.

Order (one Telegram message, split into parts if long):

1. In brief: three lines (what changed, what matters, does anything need attention).
2. Market: S&P 500 and Nasdaq 100 today and over 5 days, plus the regime, so a stock's
   move can be read as stock-specific or market-wide.
3. Your holdings: each position against the reason you bought it (intact, weakening,
   broken), with the evidence.
4. One card per stock: price line, stance with confidence (or why there is none), what
   moved and the likely reason, why it matters, bull/bear, what to watch next and what
   would change the view, with numbered sources.
5. Raw data: the digest's numbers table, sentiment, filings, insiders, candidates.

Everything Claude wrote has passed the validator (citations, copied numbers, no position
sizing). The fallback when Claude can't run is the classic digest (``render.py``).
"""

from __future__ import annotations

from typing import Any

from market_intel.delivery import render as digest_render
from market_intel.delivery.digest import Digest, TickerRow
from market_intel.delivery.research import STANCE_LABELS, _cite, _day, _money, _Out, _pct

FOOTER = (
    "Claude explains and flags; you decide. Decision support, not financial advice. "
    "Position sizing is your call."
)
THESIS_ICON = {"intact": "🟢", "weakening": "🟡", "broken": "🔴", "no_thesis": "⚪"}


def market_line(market: dict[str, Any] | None) -> str:
    """Deterministic one-liner from the manifest's market block (always correct numbers)."""
    if not market:
        return "Market data unavailable."
    parts = []
    for i in market.get("indexes") or []:
        if i.get("change_1d_pct") is None:
            parts.append(f"{i['name']}: no prices yet")
            continue
        parts.append(
            f"{i['name']} {_pct(i['change_1d_pct'])} today, {_pct(i.get('change_5d_pct'))} 5d"
        )
    r = market.get("regime") or {}
    if r.get("regime") and r["regime"] != "unknown":
        parts.append(f"regime {r['regime'].upper()} ({r['rule']})")
    return " · ".join(parts)


def _price_line(row: TickerRow | None, market: dict[str, Any] | None, as_of) -> str:
    if row is None or row.close is None:
        return "no price data"
    late = as_of and row.trade_date and row.trade_date < as_of
    when = f"on {row.trade_date.day} {row.trade_date:%b}" if late else "today"
    line = f"{row.close:.2f} {_pct(row.change_1d_pct)} {when}, {_pct(row.change_5d_pct)} 5d"
    first = next(
        (i for i in (market or {}).get("indexes") or [] if i.get("change_1d_pct") is not None),
        None,
    )
    if first and not late:
        line += f" (market {_pct(first['change_1d_pct'])})"
    return line


def _brief(out: _Out, final: dict[str, Any]) -> None:
    b = final.get("brief") or {}
    lines = [
        ("What changed", b.get("changed")),
        ("What matters", b.get("matters")),
        ("Needs your attention", b.get("attention")),
    ]
    lines = [(k, v) for k, v in lines if v]
    out.add(out.bold("In brief"))
    if lines:
        for k, v in lines:
            out.add(f"• {out.bold(k + ':')} {out.esc(v)}")
    elif final.get("summary"):
        out.add(out.esc(final["summary"]))
    out.add()


def _market(out: _Out, final: dict[str, Any], market: dict[str, Any] | None) -> None:
    out.add(out.bold("🌍 Market") + " " + out.esc(market_line(market)))
    mc = final.get("market_context")
    if mc and mc.get("text"):
        numbers: dict[str, int] = {}
        out.add(out.esc(mc["text"]) + _cite(mc["source_ids"], numbers))
        _sources_line(out, numbers, mc.get("_sources") or {})
    out.add()


def _sources_line(out: _Out, numbers: dict[str, int], srcs: dict[str, Any]) -> None:
    if not numbers:
        return
    refs = []
    for sid, n in numbers.items():
        s = srcs.get(sid) or {}
        refs.append(f"[{n}] " + out.link(s.get("label", sid)[:70], s.get("url")))
    out.add(("<i>Sources:</i> " if out.html else "Sources: ") + " · ".join(refs))


def _holdings(out: _Out, final: dict[str, Any], portfolio: dict[str, Any] | None) -> None:
    positions = (portfolio or {}).get("positions") or []
    if not positions:
        return
    items = {it["ticker"]: it for it in final.get("items") or []}
    out.add(out.bold("💼 Your holdings: thesis check"))
    for p in positions:
        sym = p["symbol"]
        if "value_usd" in p:
            perf = (
                f"{_money(p['value_usd'])}, {_pct(p.get('return_pct'))} since {_day(p['buy_date'])}"
            )
            if p.get("benchmark_return_pct") is not None:
                perf += f" (S&P 500 {_pct(p['benchmark_return_pct'])})"
        else:
            perf = p.get("note", "no price data")
        tc = (items.get(sym) or {}).get("thesis_check") or {}
        status = tc.get("status")
        icon = THESIS_ICON.get(status or "", "❔")
        label = (status or "not checked today").replace("_", " ").upper()
        out.add(f"{icon} {out.bold(sym)} {out.esc(perf)}")
        thesis = tc.get("thesis") or p.get("thesis")
        out.add(out.esc(f'   Your reason: "{thesis}" → {label}' if thesis else f"   → {label}"))
        for c in (tc.get("evidence") or [])[:2]:
            out.add(out.esc(f"   • {c['text']}"))
    if final.get("portfolio_note"):
        out.add(out.esc(final["portfolio_note"]))
    out.add()


def _card(out: _Out, it: dict[str, Any], d: Digest, market: dict[str, Any] | None) -> None:
    numbers: dict[str, int] = {}
    stance = it.get("stance")
    row = next((r for r in d.rows if r.symbol == it["ticker"]), None)
    head = f"{it['ticker']} · {STANCE_LABELS.get(stance, 'NO STANCE')}"
    detail = f"confidence {it.get('confidence', '?')}"
    if it.get("horizon") and stance:
        detail += f", {it['horizon']}"
    if it.get("held"):
        detail += ", you own it"
    out.add(f"{out.bold(head)} ({out.esc(detail)})")
    out.add(out.esc(_price_line(row, market, d.as_of)))
    if it.get("headline"):
        out.add(f"<i>{out.esc(it['headline'])}</i>" if out.html else it["headline"])
    move = it.get("move")
    if move:
        out.add(
            out.bold("Move:") + " " + out.esc(move["text"]) + _cite(move["source_ids"], numbers)
        )
    elif it.get("what_happened"):
        out.add(out.esc(it["what_happened"]))

    def bullets(title: str, claims: list[dict[str, Any]]) -> None:
        if not claims:
            return
        out.add(out.bold(title))
        for c in claims:
            out.add(out.esc(f"• {c['text']}") + _cite(c["source_ids"], numbers))

    bullets("Why it matters", it.get("reasons") or [])
    trend = it.get("trend")
    if trend:
        out.add(
            out.bold("Trend:") + " " + out.esc(trend["text"]) + _cite(trend["source_ids"], numbers)
        )
    bullets("Bull case", it.get("bull") or [])
    bullets("Bear case", it.get("bear") or [])
    bullets("Watch next", it.get("watch_next") or [])
    if not it.get("watch_next") and it.get("check_next"):
        out.add(out.bold("Watch next:") + " " + out.esc(it["check_next"]))
    if it.get("change_view_if"):
        out.add(out.bold("Would change the view:") + " " + out.esc(it["change_view_if"]))
    if not stance and it.get("stance_withheld_reason") and it.get("depth") == "full":
        out.add(out.esc(f"Why no stance: {it['stance_withheld_reason']}"))
    for dis in it.get("disagreements") or []:
        if not dis.get("resolved"):
            out.add(out.esc(f"⚖ Open question: {dis.get('topic', '')}: {dis.get('views', '')}"))
    if it.get("missing_data"):
        out.add(out.esc("Missing data: " + "; ".join(it["missing_data"])))
    _sources_line(out, numbers, it.get("_sources") or {})
    out.add()


def render(
    final: dict[str, Any],
    manifest: dict[str, Any],
    d: Digest,
    as_html: bool,
    raw_data: str = "bottom",
) -> str:
    out = _Out(as_html)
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
            out.add(out.esc(f"• {w}"))
    out.add()
    _brief(out, final)
    market = manifest.get("market")
    _market(out, final, market)
    _holdings(out, final, manifest.get("portfolio"))
    items = sorted(
        final.get("items") or [],
        key=lambda i: (i.get("depth") != "full", not i.get("held")),
    )
    out.add(out.bold("📌 Stock by stock"))
    out.add()
    for it in items:
        _card(out, it, d, market)
    v = final.get("validation") or {}
    check = (
        f"Checked: {v.get('claims_total', 0)} claims, {v.get('claims_removed', 0)} removed as "
        f"unsupported; {v.get('stances_withheld', 0)} stance(s) withheld."
        if v
        else ""
    )
    text = "\n".join(out.lines).strip()
    if raw_data == "bottom":
        if as_html:
            raw = "\n\n".join(["<b>📎 Raw data</b>", *digest_render.raw_data_html(d)])
        else:
            raw = "\n".join(["RAW DATA", *digest_render.raw_data_text(d)])
        text += "\n\n" + raw
    tail = " ".join(x for x in (check, FOOTER) if x)
    # Footer on the last block's line group, so a split never sends it on its own.
    text += f"\n<i>{out.esc(tail)}</i>" if as_html else f"\n\n{tail}"
    return text.strip() + "\n"
