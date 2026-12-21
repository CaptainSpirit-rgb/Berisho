"""Which headlines are worth showing or scoring for a company.

Yahoo's per-ticker feed mixes real news with listicles, market roundups and articles
about other companies. Fixed rules, all tunable in the ``news:`` block of settings.yaml,
judge each headline:

* **Source**: ``top`` (wires, major papers, press releases), ``normal``, ``low`` (stock
  commentary sites) or ``blocked``.
* **Subject**: ``primary`` when the company is named early in the headline with no other
  company before it, ``mention`` when it only comes up later, ``none`` otherwise. For a
  bank, headlines about its analysts' calls on *other* stocks are ``none``.
* **Kind**: ``roundup`` (whole-market columns), ``clickbait`` or ``news``.

``rank`` orders what the digest and the research packets show. ``counts_for_sentiment``
picks what the sentiment signal uses. ``find_driver`` looks for the headline that says why
a stock moved. Everything stays in the ``news`` table; the rules run when it is read, so
changing them also re-filters history.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from market_intel.config import Security

TIER_POINTS = {"top": 3.0, "normal": 2.0, "low": 0.5, "blocked": 0.0}
PRIMARY_WITHIN_WORDS = 5  # the company must be named this early to be the subject

_CORPORATE = re.compile(
    r"^the\s+|[,.]?\s+(inc|corp|corporation|company|co|plc|ltd|holdings|group)\.?$|\s*&\s*co\.?$",
    re.I,
)
_PREFIX = re.compile(r"^(update|exclusive|breaking|market chatter|analysis)\s*:\s*", re.I)
_CATALYST = re.compile(
    r"\b(earnings|results|revenue|profit|guidance|outlook|forecast|acqui\w+|takeover|merger|"
    r"buyout|lawsuit|sues?|sued|antitrust|doj|ftc|sec|probe|investigat\w+|charges?|fined?|"
    r"recall|layoffs?|cuts? jobs|ceo|cfo|resigns?|steps? down|board|deal|partnership|"
    r"contract|upgrade[sd]?|downgrade[sd]?|tariffs?|export|ban|dividend|buyback|bonds?|"
    r"launch\w*|unveils?|approv\w+|court|judge|appeal|strike|outage|breach)\b",
    re.I,
)
_EARNINGS = re.compile(r"\b(earnings|results|guidance|outlook|forecast|revenue)\b", re.I)
# A broker's call on something else ("JPMorgan upgrades Wells Fargo"), not news about it.
_ANALYST_VOICE = re.compile(
    r"^\W*(?:chase\s+)?(?:(?:just|still|also|now)\s+)*"
    r"(?:analysts?|strategists?|economists?|upgrade[sd]?|downgrade[sd]?|initiates?|sees?|"
    r"maps? out|tells? (?:investors|clients)|turns? (?:cautious|bullish|bearish|positive)|"
    r"revamps?|reiterates?|maintains?|says buy|diversified|equity premium|"
    r"\w+ (?:[\w&]+ ){0,4}(?:etf|price target|target|rating)\b)",
    re.I,
)
_UP = re.compile(
    r"\b(jump|surg|soar|rall(?:y|i)|ris(?:e|ing)|rose|gain|climb|pop(?:s|ped)?\b|rebound|"
    r"spik|leap|leads?\b|adds? \$)\w*",
    re.I,
)
_DOWN = re.compile(
    r"\b(fall|fell|drop|plung|slid|sink|sank|tumbl|slump|los(?:e|es|t)\b|crash|declin|"
    r"crushed|sell-?off|plummet|dip(?:s|ped)?\b)\w*",
    re.I,
)
_BECAUSE = re.compile(r"\b(as|after|on|amid|following|because|over|thanks to)\b", re.I)
_STOP = frozenset(
    "a an the and or of to in on for by with at as from is are be its it this that will "
    "says said after over new how why what stock stocks shares".split()
)


@dataclass(frozen=True)
class Verdict:
    tier: str  # top | normal | low | blocked
    subject: str  # primary | mention | none
    kind: str  # news | clickbait | roundup
    score: float


class NewsRules:
    """The ``news:`` settings with patterns compiled."""

    def __init__(self, settings: dict[str, Any]):
        cfg = settings.get("news") or {}
        src = cfg.get("sources") or {}
        self.tiers = {
            _norm(name): tier for tier in ("top", "low", "blocked") for name in src.get(tier) or []
        }
        self.clickbait = [re.compile(p, re.I) for p in cfg.get("clickbait_patterns") or []]
        self.roundup = [re.compile(p, re.I) for p in cfg.get("roundup_patterns") or []]
        self.other_companies = tuple(cfg.get("other_companies") or ())
        self.min_score = float(cfg.get("min_display_score", 2.5))

    def tier(self, source: str) -> str:
        return self.tiers.get(_norm(source), "normal")

    def judge(self, headline: str, source: str, sec: Security) -> Verdict:
        tier = self.tier(source)
        kind = (
            "roundup"
            if any(p.search(headline) for p in self.roundup)
            else "clickbait"
            if any(p.search(headline) for p in self.clickbait)
            else "news"
        )
        subject = self._subject(headline, sec)
        score = TIER_POINTS[tier] + (2.0 if subject == "primary" else 0.0)
        if _CATALYST.search(headline):
            score += 1.0
        if kind == "clickbait":
            score -= 2.0
        if headline.rstrip().endswith("?"):
            score -= 1.0
        return Verdict(tier, subject, kind, score)

    def _subject(self, headline: str, sec: Security) -> str:
        text = _PREFIX.sub("", headline)
        if re.search(rf"\((?:[A-Z]+:\s*)?{re.escape(sec.symbol)}\)", text):
            return "primary"
        found = _company_pattern(sec).search(text)
        if not found:
            return "none"
        if sec.analyst_house and _ANALYST_VOICE.match(_after_name(text, found.end())):
            return "none"
        before = text[: found.start()]
        own = _company_pattern(sec)
        rivals = [c for c in self.other_companies if not own.search(c)]
        if any(_word(c).search(before) for c in rivals):
            return "mention"
        return "primary" if len(before.split()) < PRIMARY_WITHIN_WORDS else "mention"

    def counts_for_sentiment(self, headline: str, source: str, sec: Security) -> bool:
        v = self.judge(headline, source, sec)
        return v.subject == "primary" and v.tier != "blocked" and v.kind == "news"

    def rank(self, rows: Iterable[dict[str, Any]], sec: Security, limit: int) -> list[dict]:
        """The best headlines about ``sec``, best first, one per story. Fewer than
        ``limit`` (or none) when the rest isn't about the company or is filler."""
        judged = []
        for row in rows:
            v = self.judge(row["headline"], row["source"], sec)
            if v.subject == "none" or v.tier == "blocked" or v.kind == "roundup":
                continue
            if v.score >= self.min_score:
                judged.append((v.score, row["published_at"], row))
        judged.sort(key=lambda j: (j[0], j[1]), reverse=True)
        out: list[dict] = []
        for _, _, row in judged:
            if len(out) >= limit:
                break
            if not any(same_story(row["headline"], o["headline"], sec) for o in out):
                out.append(row)
        return out

    def find_driver(
        self, rows: Iterable[dict[str, Any]], sec: Security, change_pct: float
    ) -> dict[str, Any] | None:
        """The headline that best says why ``sec`` moved: it names the company, a move in
        the right direction and, ideally, a cause ("shares jump 12% as ...")."""
        move = _UP if change_pct > 0 else _DOWN
        best = None
        for row in rows:
            text = row["headline"]
            tier = self.tier(row["source"])
            if tier == "blocked" or any(p.search(text) for p in self.clickbait):
                continue
            named = _company_pattern(sec).search(text)
            moved = move.search(text, named.end()) if named else None
            if not moved:
                continue
            score = TIER_POINTS[tier]
            score += 2.0 if _BECAUSE.search(text, moved.end()) else 0.0
            score += 1.0 if self._subject(text, sec) == "primary" else 0.0
            score += 1.0 if re.search(r"\d%", text) else 0.0
            score -= 1.0 if text.rstrip().endswith("?") else 0.0
            key = (score, row["published_at"])
            if score >= 4.0 and (best is None or key > best[0]):
                best = (key, row)
        return best[1] if best else None

    def find_peer_news(self, rows: Iterable[dict[str, Any]], sec: Security) -> dict | None:
        """The best earnings headline about one of the company's peers, for moves that no
        headline about the company itself explains."""
        best = None
        for symbol, name in sec.peers:
            peer = Security(symbol, name)
            for row in rows:
                v = self.judge(row["headline"], row["source"], peer)
                if v.subject != "primary" or v.tier == "blocked" or v.kind != "news":
                    continue
                key = (v.score, row["published_at"])
                if _EARNINGS.search(row["headline"]) and (best is None or key > best[0]):
                    best = (key, row)
        return best[1] if best else None


def aliases(sec: Security) -> tuple[str, ...]:
    """Names a headline may use: the configured ones, or the company name without
    'The', 'Inc.', 'Corporation' and so on."""
    if sec.aliases:
        return sec.aliases
    name, prev = sec.name.strip(), None
    while name != prev:
        prev, name = name, _CORPORATE.sub("", name).strip()
    return (name,) if name else ()


@lru_cache(maxsize=512)
def _company_pattern(sec: Security) -> re.Pattern[str]:
    parts = [rf"(?i:\b{re.escape(a)}\b)" for a in aliases(sec)]
    # A bare ticker is case-sensitive; one- and two-letter ones are ordinary words.
    parts.append(
        rf"\b{re.escape(sec.symbol)}\b" if len(sec.symbol) > 2 else rf"\${re.escape(sec.symbol)}\b"
    )
    return re.compile("|".join(parts))


@lru_cache(maxsize=512)
def _word(name: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(name)}\b", re.I)


def _after_name(text: str, end: int) -> str:
    return re.sub(r"^['’]s\b", "", text[end:])


def _norm(source: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", source.lower())


def _story_words(headline: str, sec: Security) -> set[str]:
    text = _company_pattern(sec).sub(" ", headline).lower()
    return {w for w in re.findall(r"[a-z0-9$%][\w$%.-]+", text) if w not in _STOP}


def same_story(a: str, b: str, sec: Security) -> bool:
    """Two headlines about one event: they share half of the shorter one's words."""
    x, y = _story_words(a, sec), _story_words(b, sec)
    shared = len(x & y)
    return shared >= 2 and shared / min(len(x), len(y)) >= 0.5


def by_symbol(securities: Sequence[Security]) -> dict[str, Security]:
    return {s.symbol: s for s in securities}
