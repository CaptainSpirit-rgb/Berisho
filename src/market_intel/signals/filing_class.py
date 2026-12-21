"""Tell routine 8-Ks from ones that may change the picture.

An 8-K item code covers very different events: 8.01 can be a routine bond sale or a
failed drug trial, 5.02 a new director or a CEO's sudden exit. Keyword rules on the text
of the main document (not the exhibits or the cover page) sort them into:

* ``routine``: debt offerings, credit facilities, regular dividends, shareholder vote
  results, bylaw changes. Listed in the digest, but never flagged.
* ``board``: a director joins or leaves, no executive change. Worth a line, ranked lower.
* ``material``: everything else, and anything whose text isn't available.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from market_intel.collectors.filing_text import strip_cover


@dataclass(frozen=True)
class FilingClass:
    kind: str  # routine | board | material
    label: str = ""  # plain-language event, e.g. "debt offering"


MATERIAL = FilingClass("material")

_ADMIN_ITEMS = {"5.03": "bylaws/charter amended", "5.07": "shareholder vote results"}
_FINANCING_ITEMS = {"1.01", "2.03", "7.01", "8.01"}

_DEBT = re.compile(
    r"\b(?:senior|subordinated|fixed|floating|medium-term|unsecured)[\w\s-]{0,40}\bnotes\b"
    r"|\bnotes due 20\d\d|\bdebentures?\b|aggregate principal amount",
    re.I,
)
_AMOUNT = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)\s*(billion|million)?", re.I)
_CREDIT = re.compile(r"\b(?:revolving )?credit (?:facility|agreement)\b|commercial paper", re.I)
_DIVIDEND = re.compile(r"declared\b[^.]{0,80}\bdividend", re.I)
_DIVIDEND_CHANGE = re.compile(r"\b(?:increas|rais|special|suspend|reduc|cut|eliminat)\w*", re.I)
# Any of these and the filing is treated as material, whatever else it says.
_NOT_ROUTINE = re.compile(
    r"\bmerger\b|\bto acquire\b|(?:proposed|pending|finance the|fund the) acquisition"
    r"|\bconvertible\b|\bexchangeable\b|shares of (?:its |the company.s )?common stock"
    r"|notice of default|default has occurred|bankruptcy|chapter 11|impairment|going concern"
    r"|restat(?:e|ement)|investigation|settlement|tender offer|waiver|forbearance",
    re.I,
)
_PEOPLE_MOVE = re.compile(
    r"\b(?:resign|retir|appoint|elect|depart|terminat|succeed|reinstat|step(?:s|ped)? down|"
    r"remov|transition)\w*",
    re.I,
)
_EXECUTIVE = re.compile(
    r"\bchief \w+(?: \w+)? officer\b|\bC[EFO]O\b|\bpresident\b|principal (?:accounting|financial|"
    r"executive|operating) officer|named executive officer",
    re.I,
)
_DIRECTOR = re.compile(r"\bdirectors?\b|\bthe board\b", re.I)


def _amount(text: str) -> str:
    """The deal size as "$3.0B ", when the text gives exactly one large amount."""
    found = set()
    for number, unit in _AMOUNT.findall(text):
        value = float(number.replace(",", "") or 0) * {"billion": 1e9, "million": 1e6}.get(
            unit.lower(), 1
        )
        if value >= 1e7:
            found.add(value)
    if len(found) != 1:
        return ""
    value = found.pop()
    return f"${value / 1e9:.1f}B " if value >= 1e9 else f"${value / 1e6:.0f}M "


def classify(items: str | None, main_text: str) -> FilingClass:
    codes = {c.strip() for c in (items or "").split(",")} - {"", "9.01"}
    if codes and codes <= set(_ADMIN_ITEMS):
        return FilingClass("routine", "; ".join(_ADMIN_ITEMS[c] for c in sorted(codes)))
    text = " ".join(strip_cover(main_text).split())
    if not codes or not text:
        return MATERIAL
    if codes <= _FINANCING_ITEMS and not _NOT_ROUTINE.search(text):
        if _DEBT.search(text):
            return FilingClass("routine", f"{_amount(text)}debt offering")
        if _CREDIT.search(text):
            return FilingClass("routine", "credit facility")
        if _DIVIDEND.search(text) and not _DIVIDEND_CHANGE.search(text):
            return FilingClass("routine", "regular dividend")
    if codes == {"5.02"}:
        # The item heading itself names officers and directors; judge the sentences after it.
        body = re.sub(r"Item\s+5\.02\.?.{0,40}Departure of Directors.*?Officers\.", "", text)
        moves = [s for s in re.split(r"(?<=[a-z)]\.)\s+", body) if _PEOPLE_MOVE.search(s)]
        if any(_DIRECTOR.search(s) for s in moves) and not any(_EXECUTIVE.search(s) for s in moves):
            return FilingClass("board", "board change, no executive change")
    return MATERIAL
