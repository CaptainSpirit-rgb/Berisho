"""The "analysis" part of the digest: a short summary, the few items worth attention and
background notes for the rest.

Two sources fill the same structure:

* ``llm.briefs`` asks Claude to write it from the digest's numbers and filing text;
* ``rule_based`` below writes plainer notes from fixed rules. It is the fallback when the
  Claude API key is missing or a call fails, so a digest always goes out.

Neither invents numbers: every figure comes from the stored data.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from market_intel.delivery.digest import Digest, MoveContext, TickerRow, describe_items


@dataclass
class Item:
    symbol: str
    headline: str
    what: str
    why: str
    bull: str = ""
    bear: str = ""
    check_next: str = ""
    sources: list[str] = field(default_factory=list)


@dataclass
class Analysis:
    summary: str
    items: list[Item]
    background: list[str]
    source: str  # "claude" or "rules"
    model: str | None = None
    cost_usd: float | None = None
    cached: bool = False
    note: str = ""  # why Claude wasn't used, shown in the footer

    @classmethod
    def from_dict(cls, data: dict[str, Any], **kwargs: Any) -> Analysis:
        items = [
            Item(
                symbol=i.get("symbol", ""),
                headline=i.get("headline", ""),
                what=i.get("what", ""),
                why=i.get("why", ""),
                bull=i.get("bull", ""),
                bear=i.get("bear", ""),
                check_next=i.get("check_next", ""),
                sources=list(i.get("sources") or []),
            )
            for i in data.get("items") or []
        ]
        return cls(
            summary=data.get("summary", ""),
            items=items,
            background=list(data.get("background") or []),
            **kwargs,
        )


def _pct(v: float | None) -> str:
    return f"{v:+.1f}%" if v is not None else "n/a"


def relative_5d(row: TickerRow, market: TickerRow | None) -> float | None:
    if row.change_5d_pct is None or market is None or market.change_5d_pct is None:
        return None
    return row.change_5d_pct - market.change_5d_pct


def regime_sentence(d: Digest) -> str:
    from market_intel.signals.regime import describe

    r = d.regime
    if not r or "regime" not in r:
        return "The market regime is unknown (not enough benchmark history yet)."
    gap = 100 * (r["close"] / r["ma"] - 1)
    side = "above" if gap >= 0 else "below"
    if r.get("method") == "multi":
        return f"The market regime is {describe(r)}."
    return (
        f"The market is in a {r['regime'].upper()} regime: {r['benchmark']} closed "
        f"{abs(gap):.1f}% {side} its {r['ma_days']}-day average."
    )


def _money(v: float | None) -> str:
    v = v or 0
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= div:
            return f"${v / div:.1f}{suffix}"
    return f"${v:.0f}"


# Words that mark the sentences worth quoting from a filing, by 8-K item.
HIGHLIGHT_WORDS = {
    "2.02": (
        "revenue",
        "net income",
        "net loss",
        "earnings per share",
        "per diluted share",
        "gross margin",
        "outlook",
        "guidance",
        "expects",
        "expected to",
    ),
    "5.02": (
        "resign",
        "retire",
        "appoint",
        "elected",
        "named",
        "succeed",
        "depart",
        "terminat",
        "reinstat",
        "step down",
        "interim",
        "chief executive",
        "chief financial",
        "ceo",
        "cfo",
    ),
    "1.01": ("agreement", "acquire", "merger"),
    "2.01": ("acquisition", "completed", "disposition"),
    "2.05": ("restructuring", "workforce", "charges"),
    "2.06": ("impairment",),
}
# SEC cover-page and legal boilerplate that can contain the key words but says nothing.
BOILERPLATE = (
    "check mark",
    "registrant",
    "exchange act",
    "securities act",
    "rule 14a",
    "rule 13e",
    "rule 14d",
    "commission file",
    "emerging growth",
    "forward-looking",
    "legal opinion",
    "opinion as to the legality",
    "pursuant to",
    "incorporated by reference",
    "safe harbor",
    # 8-K item titles and exhibit lists: they name the event type but say nothing about it
    "departure of directors or certain officers",
    "results of operations and financial condition",
    "entry into a material definitive agreement",
    "financial statements and exhibits",
    "regulation fd disclosure",
    "press release, dated",
    "attached as exhibit",
    "furnished as exhibit",
    "filed as exhibit",
)
_ITEM_HEADING = re.compile(r"^(item\s+\d+\.\d+|exhibit\s+\d)", re.IGNORECASE)
# Split after . ! ? but not after a title, month or company abbreviation ("Mr. Huang",
# "Dec. 9", "Co. said") or an initial ("Howard G. Buffett").
_ABBREV = (
    *("Mr", "Ms", "Mrs", "Dr", "Jr", "Sr", "St", "Co", "Inc", "Corp", "Ltd", "No", "vs"),
    *("Jan", "Feb", "Mar", "Apr", "Aug", "Sep", "Sept", "Oct", "Nov", "Dec"),
)
_SENTENCE = re.compile(
    "".join(rf"(?<!\b{a}\.)" for a in _ABBREV) + r"(?<!\b[A-Z]\.)(?<=[.!?])\s+(?=[A-Z(\"“])"
)
# A line ending like this was cut by the filing's own line wrapping, not by a paragraph.
_CUT_LINE = re.compile(
    r"(,|\b(a|an|and|as|at|by|for|from|in|of|or|that|the|to|which|with|its|his|her))$", re.I
)
_HAS_FACT = re.compile(r"\d|\beffective\b", re.I)


def highlights(
    text: str, items: str | None, max_sentences: int = 3, max_len: int = 300
) -> list[str]:
    """The sentences of a filing that say most about the item (e.g. revenue and outlook for
    results): the most key words, plus a date or figure. Quoted verbatim and whole."""
    words: tuple[str, ...] = ()
    for code in (c.strip() for c in (items or "").split(",")):
        words += HIGHLIGHT_WORDS.get(code, ())
    if not words or not text:
        return []
    scored: list[tuple[int, int, str]] = []
    for n, sentence in enumerate(_sentences(text)):
        hits = sum(w in sentence.lower() for w in words)
        if hits and 25 <= len(sentence) <= max_len:
            scored.append((hits + bool(_HAS_FACT.search(sentence)), n, sentence))
    if not scored:
        return []
    enough = min(2, max(points for points, _, _ in scored))
    picked: list[tuple[int, str]] = []
    for points, n, sentence in sorted(scored, key=lambda x: (-x[0], x[1])):
        if points < enough or len(picked) >= max_sentences:
            break
        if not any(_says_the_same(sentence, other) for _, other in picked):
            picked.append((n, sentence))
    return [sentence for _, sentence in sorted(picked)]


def _says_the_same(a: str, b: str) -> bool:
    """Press release and 8-K usually state the event twice in slightly different words."""
    x, y = ({w for w in re.findall(r"[\w$%.]{4,}", t.lower())} for t in (a, b))
    return len(x & y) >= 0.5 * min(len(x), len(y)) if x and y else a == b


def _lines(text: str):
    """The text's lines, with sentences that the filing wrapped over several lines joined."""
    held = ""
    for line in html.unescape(html.unescape(text)).splitlines():  # some are double-escaped
        line = line.strip()
        if held and (line[:1].islower() or _CUT_LINE.search(held)):
            held = f"{held} {line}"
            continue
        if held:
            yield held
        held = line
    if held:
        yield held


def _sentences(text: str):
    """Whole sentences of a filing, without SEC boilerplate, item headings or contacts."""
    for line in _lines(text):
        for sentence in _SENTENCE.split(line):
            sentence = sentence.strip().lstrip("•·▪-–* ").strip()
            low = sentence.lower()
            if _ITEM_HEADING.match(sentence) or any(b in low for b in BOILERPLATE):
                continue
            if "@" in sentence or sentence[:1].islower():  # contact details, fragments
                continue
            yield sentence


def lead_sentences(text: str, max_sentences: int = 2, min_len: int = 60, max_len: int = 300):
    """The first real sentences of a filing (the press release comes first), used when no
    sentence matches the item's key words, so the note still says what happened."""
    picked = []
    for sentence in _sentences(text):
        if min_len <= len(sentence) <= max_len and sentence[-1:] in '.!?"”':
            picked.append(sentence)
        if len(picked) >= max_sentences:
            break
    return picked


def _move_text(row: TickerRow, market: TickerRow | None, as_of=None) -> str:
    day = (
        f"on {row.trade_date.day} {row.trade_date:%b}"
        if as_of and row.trade_date and row.trade_date < as_of
        else "on the day"
    )
    text = f"{_pct(row.change_1d_pct)} {day}"
    if (
        market
        and None not in (row.change_1d_pct, market.change_1d_pct)
        and row.trade_date == market.trade_date
    ):
        gap = row.change_1d_pct - market.change_1d_pct
        text += f" ({abs(gap):.1f} points {'better' if gap >= 0 else 'worse'} than {market.symbol})"
    text += f", {_pct(row.change_5d_pct)} over 5 days"
    if row.volume_ratio is not None and row.volume_ratio >= 1.5:
        text += f", on {row.volume_ratio:.1f}x normal volume"
    return text


def _why_it_moved(move: MoveContext | None) -> tuple[str, str]:
    """(why, check next) for a big move that no filing explains."""
    if move is None:
        return "No company filing explains this move.", ""
    why = []
    if move.driver:
        why.append("No company filing explains this move. The likely driver is the first headline.")
        check = "Confirm the driver in the full article: a headline is a lead, not proof."
    elif move.peer_news:
        why.append(
            "No filing or company headline explains this move. A peer reported, which may "
            "have moved the group (first headline)."
        )
        check = "Read the peer's results for what they imply for this company."
    else:
        why.append("No filing and no headline in the feed explains this move.")
        check = "Look for analyst actions or sector news."
    same_day = [move.sector] if move.sector else []
    same_day += move.peers
    if same_day:
        listing = ", ".join(f"{sym} {_pct(chg)}" for sym, chg in same_day)
        why.append(f"Same day, sector fund and peers: {listing}.")
    return " ".join(why), check


def rule_based(
    d: Digest,
    settings: dict[str, Any],
    note: str = "",
    filing_text: Callable[[str], str] | None = None,
) -> Analysis:
    """Notes from fixed rules. A stock's points (``scoring.weights``) decide whether it is
    in "What matters" and in what order. ``filing_text(accession_no)`` returns a filing's
    stored text (press release first); when given, key sentences are quoted from it."""
    dig = settings.get("digest", {})
    big_move = float(dig.get("big_move_pct", 5.0))
    rel_move = float(dig.get("relative_move_pct", 8.0))
    max_items = int(dig.get("max_items", 5))
    min_score = float(dig.get("min_item_score", 0.5))
    move_weight = float(settings.get("scoring", {}).get("weights", {}).get("price_move", 1.0))

    eight_ks_by: dict[str, list[dict[str, Any]]] = {}
    for f in d.filings:
        if f["form_type"].startswith("8-K") and f["event"].kind != "routine":
            eight_ks_by.setdefault(f["symbol"], []).append(f)
    flags_by: dict[str, list[str]] = {}
    for sym, text in d.flags:
        if not text.startswith("new 8-K"):
            flags_by.setdefault(sym, []).append(text)
    insiders_by = {i["symbol"]: i for i in d.insiders}

    candidates = []
    for row in d.rows:
        if row.close is None:
            continue
        rel = relative_5d(row, d.market)
        size = max(abs(row.change_1d_pct or 0) / big_move, abs(rel or 0) / rel_move)
        score = d.points.get(row.symbol, 0.0)
        if size >= 1:
            score += move_weight * min(size, 2.0)
        if score and score >= min_score:
            candidates.append((score, abs(rel or 0), row, size >= 1))
    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)

    items = []
    for _, _, row, big in candidates[:max_items]:
        eight_ks = eight_ks_by.get(row.symbol, [])
        buys = (insiders_by.get(row.symbol) or {}).get("buyers") or 0
        what, why, check, sources = [], [], [], []
        for f in eight_ks:
            desc = f["event"].label or describe_items(f["items"]) or "no item numbers"
            what.append(f"Filed an {f['form_type']} ({desc}).")
            text = filing_text(f["accession_no"]) if filing_text else ""
            quotes = highlights(text, f["items"]) or lead_sentences(text)
            if quotes:
                what.append("From the filing: " + " ".join(f'"{q}"' for q in quotes))
            if f["url"]:
                sources.append(f["url"])
        if buys:
            ins = insiders_by[row.symbol]
            what.append(
                f"{buys} insider(s) bought {_money(ins['buy_value'])} on the open market "
                f"in the last {d.windows.get('insiders', 30)} days"
                + (
                    f"; {ins['sellers']} sold {_money(ins['sell_value'])}."
                    if ins["sellers"]
                    else "."
                )
            )
        for t in flags_by.get(row.symbol, []):
            what.append(f"{t[0].upper()}{t[1:]}.")

        codes = {c.strip() for f in eight_ks for c in (f["items"] or "").split(",")} - {"", "9.01"}
        board_only = bool(eight_ks) and all(f["event"].kind == "board" for f in eight_ks)
        if big and "2.02" in codes:
            why.append(
                "The move came right after an earnings filing, so the results or guidance are "
                "the likely cause."
            )
        elif big and eight_ks and not board_only:
            why.append("A large move next to a fresh company filing; the filing may explain it.")
        elif big:
            text, next_step = _why_it_moved(d.moves.get(row.symbol))
            why.append(text)
            check.append(next_step)
        if board_only:
            why.append(
                "A change on the board, not in management; it rarely changes the investment case."
            )
        elif "5.02" in codes:
            why.append("Leadership changes can signal a shift in strategy or a problem.")
        if codes - {"2.02", "5.02"}:
            why.append("Not one of the routine filing types, so worth reading.")
        if buys:
            why.append(
                "Insiders buying with their own money is one of the stronger insider signals."
            )
        if "2.02" in codes:
            check.append(
                "Read the outlook/guidance and margin lines in the press release (exhibit "
                "99.1): a drop after strong headline numbers usually means the outlook or "
                "something beneath the headline disappointed."
            )
        if "5.02" in codes and not board_only:
            check.append(
                "Check whether the change is a planned succession or a sudden departure, "
                "and whether the filing gives a reason."
            )
        if eight_ks and not codes & {"2.02", "5.02"}:
            check.append("Read the full filing to see what the event is and its size.")
        if buys:
            check.append("Look at who bought (role) and how big the buys are versus their pay.")

        items.append(
            Item(
                symbol=row.symbol,
                headline=_move_text(row, d.market, d.as_of),
                what=" ".join(what),
                why=" ".join(why) or "Unusual activity relative to its own history.",
                check_next=" ".join(c for c in check if c),
                sources=sources,
            )
        )

    featured = {i.symbol for i in items}
    filed = {f["symbol"] for f in d.filings}
    background = []
    for row in d.rows:
        if row.close is None:
            background.append(f"{row.symbol}: no price data yet.")
            continue
        if row.symbol in featured:
            continue
        rel = relative_5d(row, d.market)
        if rel is None:
            how = ""
        elif abs(rel) < 3:
            how = ", roughly in line with the market"
        else:
            how = f", {abs(rel):.1f} points {'better' if rel > 0 else 'worse'} than the market"
        line = f"{row.symbol}: {_pct(row.change_5d_pct)} over 5 days{how}."
        if row.symbol not in filed:
            line += " Nothing new filed."
        for t in flags_by.get(row.symbol, []):
            line += f" {t[0].upper()}{t[1:]}."
        news = d.headlines(row.symbol)
        if news:
            line += f' Top headline: "{news[0]["headline"]}" ({news[0]["source"]}).'
        background.append(line)
    sellers = [i for i in d.insiders if i["sellers"] and not i["buyers"]]
    if sellers:
        listing = ", ".join(
            f"{i['symbol']} {_money(i['sell_value'])} "
            f"({i['sellers']} {'person' if i['sellers'] == 1 else 'people'})"
            for i in sellers
        )
        background.append(
            f"Insider selling, last {d.windows.get('insiders', 30)} days, no buying: {listing}. "
            "Selling alone is weak evidence: insiders sell for taxes, diversification and "
            "pre-planned programs."
        )

    summary = [regime_sentence(d)]
    if d.market and d.market.change_5d_pct is not None:
        chg = d.market.change_5d_pct
        summary.append(
            f"{d.market.symbol} is {'up' if chg >= 0 else 'down'} {abs(chg):.1f}% over 5 days."
        )
    if d.news_weight != 1.0 and any("news " in t for _, t in d.flags):
        summary.append(
            f"News signals (tone and volume) count x{d.news_weight:g} in today's ranking: your "
            f"thesis found sentiment most reliable in bull markets, and this is a "
            f"{d.regime['regime']} one."
        )
    if items:
        summary.append("Worth a look today: " + ", ".join(i.symbol for i in items) + ".")
    else:
        summary.append("Nothing on the watchlist stands out today.")
    return Analysis(
        summary=" ".join(summary), items=items, background=background, source="rules", note=note
    )
