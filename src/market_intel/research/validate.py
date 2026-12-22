"""Deterministic checks on what the agents wrote (blueprint §4.6). No LLM involved, so
it doesn't share the agents' blind spots.

* Every claim cites ``source_ids`` that exist in that ticker's packet; unknown ids are
  dropped, and a claim left with none is removed.
* Numbers are copied, not computed: every number in the text must appear in the packet
  (packet values, headlines or filing text), allowing for rounding and units. A claim
  with a number that isn't there is removed; in prose fields the number is marked
  unverified.
* Insider counts ("four of five sellers") must match the packet's per-person totals.
* A claim must cite the source it comes from: when a name in it (e.g. "DOJ") appears only
  in another headline or filing, the citation is corrected, or the claim is removed if it
  says the news came from a filing that doesn't mention it.
* No position sizing or price targets: sizing is Luka's call (blueprint §0).
* Stance rule: allowed stance for held/not held, confidence at least the minimum, and the
  reasons resting on at least N independent sources (sources sharing an original, e.g.
  a headline repeating an 8-K, count once). Otherwise the stance is withheld.

Writes ``reports/final.validated.json`` and ``validation.json`` in the run directory.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIDENCE = ["low", "medium", "high"]
BRIEF_KEYS = ["changed", "matters", "attention"]  # the report's three opening lines
THESIS_STATUS = [
    "strengthening",
    "intact",
    "weakening",
    "broken",
    "insufficient_evidence",
    "no_thesis",
]
SIGNIFICANCE = ["critical", "high", "moderate", "low"]
NO_STANCE = "insufficient_evidence"
MAX_CHANGE_VIEW_ROWS = 3

_MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
_NOISE = [
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?\b",  # ISO dates/times
    r"\b\d{1,2}:\d{2}\b",  # clock times
    rf"\b{_MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b",  # Nov 20, 2026
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTHS}(?:\s+\d{{4}})?\b",  # 20 Nov 2026
    rf"\b{_MONTHS}\s+\d{{4}}\b",  # Jan 2026
    r"\b(?:10-Q|10-K|8-K|20-F|6-K|S-1|DEF 14A)(?:/A)?\b",
    r"\b(?:SC |SCHEDULE )?13[DG](?:/A)?\b",
    r"\bForm\s+\d+\b",
    r"\bS&P\s*\d+\b|\bRussell\s+\d+\b|\bNasdaq[- ]\d+\b|\bDow\s+\d+\b",
    r"\bItems?\s+\d+\.\d+\b",
    r"\b\d+[- ](?:day|week|month|year|quarter)s?(?:[- ](?:average|moving|high|low|old))?\b",
    r"\b(?:Q[1-4]|H[12]|FY|CY)\s?'?\d{0,4}\b",
    r"\b\d{1,2}[- ]\d{1,2} months\b",
]
_NOISE_RE = re.compile("|".join(_NOISE), re.IGNORECASE)
_NUM_RE = re.compile(
    r"(?<![\w.])[-+−]?\$?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s*(%|percent|pts\b|points\b|percentage points\b|bn\b|billion\b|b\b|million\b|mn\b"
    r"|m\b|thousand\b|k\b|x\b|times\b))?",
    re.IGNORECASE,
)
_SCALE = {
    "bn": 1e9,
    "billion": 1e9,
    "b": 1e9,
    "million": 1e6,
    "mn": 1e6,
    "m": 1e6,
    "thousand": 1e3,
    "k": 1e3,
}
# Advice on how much to hold. Facts about the portfolio ("KO is 76.3% of the portfolio")
# and a company's own "capital allocation" are allowed; instructions are not.
_FORBIDDEN = re.compile(
    r"\b(price target|target price|fair value of \$|position siz\w*|portfolio weight\w*|"
    r"(?<!capital )allocat(?:e|es|ing|ion)\b(?! of capital)|rebalanc\w*|"
    r"(?:put|invest|move|allocate|add|keep|hold|raise|increase|reduce|cut|trim)"
    r"(?:\s+\w+){0,3}\s+(?:to\s+)?\d+(?:\.\d+)?\s?% of)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Num:
    value: float  # absolute value, unit scale applied
    raw: float  # absolute value as written
    decimals: int
    unit: str
    text: str


def extract_numbers(text: str) -> list[Num]:
    """Numbers worth checking in a piece of text (dates, form names, '200-day' etc. skipped)."""
    cleaned = _NOISE_RE.sub(" ", text or "")
    out = []
    for m in _NUM_RE.finditer(cleaned):
        digits = m.group(1)
        unit = (m.group(2) or "").lower()
        raw = abs(float(digits.replace(",", "")))
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        if not unit and decimals == 0 and (raw < 32 or 1990 <= raw <= 2100):
            continue  # small counts ("3 insiders") and years
        out.append(Num(raw * _SCALE.get(unit, 1.0), raw, decimals, unit, m.group(0).strip()))
    return out


def _collect_values(obj: Any, out: list[float]) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, int | float):
        out.append(abs(float(obj)))
    elif isinstance(obj, str):
        for n in extract_numbers(obj):
            out.extend((n.value, n.raw))
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_values(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_values(v, out)


def number_found(n: Num, known: list[float]) -> bool:
    half_step = 0.5 * 10 ** (-n.decimals)
    targets = [(n.value, half_step * _SCALE.get(n.unit, 1.0)), (n.raw, half_step)]
    if n.unit in ("%", "percent", "pts", "points", "percentage points"):
        targets.append((n.raw / 100, half_step / 100))  # 25% vs a 0.25 fraction
    for v, tol in targets:
        tol = max(tol, 0.005 * v) + 1e-9  # rounding as written, or 0.5% either way
        if any(abs(abs(k) - v) <= tol for k in known):
            return True
    return False


@dataclass
class Context:
    """What one ticker's claims may use."""

    sources: dict[str, dict[str, Any]]
    numbers: list[float]
    freshness: dict[str, Any] | None = None
    insiders: dict[str, Any] | None = None
    texts: dict[str, str] = field(default_factory=dict)  # what each source says, if known
    names: frozenset[str] = frozenset()  # the company's own names, lower case
    fundamentals: dict[str, Any] | None = None
    unread_filings: list[str] | None = None  # 8-Ks without text; None = not known


@dataclass
class Result:
    issues: list[dict[str, Any]] = field(default_factory=list)
    claims_total: int = 0
    claims_removed: int = 0
    prose_flagged: int = 0
    stances_given: int = 0
    stances_withheld: int = 0

    def add(self, where: str, problem: str, **extra: Any) -> None:
        self.issues.append({"where": where, "problem": problem, **extra})

    def summary(self) -> dict[str, Any]:
        return {
            "claims_total": self.claims_total,
            "claims_removed": self.claims_removed,
            "prose_flagged": self.prose_flagged,
            "stances_given": self.stances_given,
            "stances_withheld": self.stances_withheld,
            "issues": len(self.issues),
        }


def load_context(run_dir: Path, packet_path: str) -> Context:
    packet = json.loads((run_dir / packet_path).read_text(encoding="utf-8"))
    nums: list[float] = []
    _collect_values({k: v for k, v in packet.items() if k != "sources"}, nums)
    sources = packet.get("sources", {})
    texts = {sid: str(s.get("label", "")) for sid, s in sources.items()}
    for f in packet.get("filings", []):
        parts = []
        for doc in f.get("documents") or []:
            if isinstance(doc, dict) and doc.get("text_file"):
                p = run_dir / doc["text_file"]
                if p.exists():
                    parts.append(p.read_text(encoding="utf-8"))
                    _collect_values(parts[-1], nums)
        if parts:
            texts[f["source_id"]] = "\n".join([texts.get(f["source_id"], ""), *parts])
        else:
            texts.pop(f.get("source_id"), None)  # not collected: can't tell what it says
    meta = packet.get("meta") or {}
    names = {w.lower() for w in re.findall(r"\w+", f"{meta.get('ticker')} {meta.get('name')}")}
    return Context(
        sources,
        nums,
        packet.get("data_freshness"),
        packet.get("insiders"),
        texts,
        frozenset(names),
        packet.get("fundamentals"),
        [
            f"{f['form']} of {f['accepted_utc'][:10]}"
            for f in packet.get("filings", [])
            if str(f.get("form")).startswith("8-K") and not isinstance(f.get("documents"), list)
        ],
    )


# ------------------------------------------------------------------- insider counts
_WORD_NUMBERS = {
    w: i
    for i, w in enumerate(
        "one two three four five six seven eight nine ten eleven twelve".split(), start=1
    )
}
_COUNT = rf"(\d{{1,2}}|{'|'.join(_WORD_NUMBERS)})"
_PEOPLE = r"(?:insiders|sellers|buyers|executives|officers|directors|[ES]?VPs)"
_N_OF_M = re.compile(
    rf"\b{_COUNT} (?:out )?of (?:the |its )?{_COUNT} (?:[\w-]+ ){{0,2}}{_PEOPLE}\b", re.I
)
_N_PEOPLE = re.compile(rf"\b{_COUNT} (?:[\w-]+ ){{0,2}}{_PEOPLE}\b", re.I)
_SALE = re.compile(r"\b(?:sold|sell|sells|selling|sales?|sellers)\b", re.I)
_PURCHASE = re.compile(r"\b(?:bought|buy|buys|buying|purchases?|buyers)\b", re.I)
_OFF_PLAN = re.compile(
    r"\b(?:outside|not under|not part of|without|non)\b[^.;]{0,30}?\b(?:10b5-1|plans?)\b", re.I
)


_OTHER_COUNT = re.compile(rf"(?<![\w.$,-]){_COUNT}(?![\w%-]|[.,]\d)", re.I)


def _count(s: str) -> int:
    return int(s) if s.isdigit() else _WORD_NUMBERS[s.lower()]


def insider_count_problem(text: str, insiders: dict[str, Any] | None) -> tuple[str | None, int]:
    """(what is wrong with the number of insiders in the text, the number it states)."""
    if not insiders or not (_SALE.search(text) or _PURCHASE.search(text)):
        return None, 0
    detail = insiders.get("sellers_detail") or []
    sellers, buyers = insiders.get("sellers") or 0, insiders.get("open_market_buyers") or 0
    total = max(sellers, buyers) if _PURCHASE.search(text) else sellers
    off_plan = sum(p.get("under_10b5_1_plan") in ("none", "some") for p in detail)
    outside = _OFF_PLAN.search(text)
    limit = off_plan if outside else total
    stated = 0
    for m in _N_OF_M.finditer(text):
        n, of = _count(m.group(1)), _count(m.group(2))
        stated = max(stated, n)
        if of not in (sellers, buyers) or n > limit or (limit == off_plan != total and n != limit):
            return f"insider count '{m.group(0)}' doesn't match the data", stated
    for m in _N_PEOPLE.finditer(_N_OF_M.sub(lambda x: " " * len(x.group(0)), text)):
        n = _count(m.group(1))
        stated = max(stated, n)
        # "5 insiders sold; 4 outside a plan": the 4 is about the plan, the 5 is everyone.
        recounted = outside and _OTHER_COUNT.search(text[m.end() : outside.start()])
        if n > (total if recounted else limit):
            return f"insider count '{m.group(0)}' doesn't match the data", stated
    return None, stated


def _cite_all_insiders(ids: list[str], stated: int, ctx: Context) -> list[str]:
    """Add the all-insiders source when the claim counts more people than it cites."""
    sid = (ctx.insiders or {}).get("source_id")
    if not sid or sid in ids or stated < 2:
        return ids
    who = {t["source_id"]: t["insider"] for t in ctx.insiders.get("largest_recent") or []}
    return ids if len({who[i] for i in ids if i in who}) >= stated else [*ids, sid]


# --------------------------------------------------------------- claims vs their sources
_FILING_WORDS = re.compile(r"\b(?:8-K|10-Q|10-K|filing|filed|press release)\b", re.I)
_TERM = re.compile(r"\b(?:[A-Z]{3,}|[A-Z][a-z][A-Za-z]{2,})\b")
_COMMON_TERMS = set(
    "sec eps ceo cfo coo cto evp svp ttm etf spy qqq usd gaap ebitda xbrl yahoo form item "
    "january february march april may june july august september october november december "
    "jan feb mar apr jun jul aug sep sept oct nov dec monday tuesday wednesday thursday "
    "friday nasdaq stock revenue earnings company board".split()
)


def _terms(text: str, own: frozenset[str]) -> list[str]:
    """Names in a claim that say where it came from (DOJ, Lutnick, Berkshire)."""
    out = []
    for m in _TERM.finditer(text):
        word = m.group(0)
        starts_sentence = re.search(r"(?:^|[.;:!?]\s+)$", text[: m.start()])
        if word.lower() in _COMMON_TERMS | own or (starts_sentence and not word.isupper()):
            continue
        out.append(word)
    return list(dict.fromkeys(out))


def _says(source_text: str, term: str) -> bool:
    return re.search(rf"\b{re.escape(term)}\b", source_text, re.I) is not None


def check_source_match(text: str, ids: list[str], ctx: Context) -> tuple[list[str], str | None]:
    """(corrected source ids, why the claim must go). Only names that some other headline
    or filing in the packet does contain count as evidence of a wrong citation."""
    if any(i not in ctx.texts for i in ids):
        return ids, None  # a cited filing's text wasn't collected
    terms = _terms(text, ctx.names)
    documents = [s for s, v in ctx.sources.items() if v.get("type") in ("headline", "filing")]
    stray: dict[str, list[str]] = {}
    for t in terms:
        if any(_says(ctx.texts[i], t) for i in ids):
            continue
        found = [s for s in documents if s in ctx.texts and _says(ctx.texts[s], t)]
        if found:
            stray[t] = found
    if not stray:
        return ids, None
    best = max(
        dict.fromkeys(s for found in stray.values() for s in found),
        key=lambda s: sum(s in found for found in stray.values()),
    )
    filings = [i for i in ids if ctx.sources[i].get("type") == "filing"]
    if filings and _FILING_WORDS.search(text):
        label = ctx.sources[best].get("label", best)
        return ids, f"the cited filing doesn't mention {', '.join(stray)} (found in: {label})"
    numbers = [n.text for n in extract_numbers(text)]
    kept = [
        i
        for i in ids
        if i not in documents
        or any(_says(ctx.texts[i], t) for t in terms)
        or any(n in ctx.texts[i] for n in numbers)
    ]
    return [*kept, best], None


def _check_claim(
    claim: dict[str, Any], text_key: str, ctx: Context, res: Result, where: str
) -> dict[str, Any] | None:
    """The cleaned claim, or None when it must be removed."""
    res.claims_total += 1
    text = str(claim.get(text_key) or "").strip()
    ids = claim.get("source_ids") or []
    if isinstance(ids, str):
        ids = [ids]
    good = [i for i in ids if i in ctx.sources]
    bad = [i for i in ids if i not in ctx.sources]
    if bad:
        res.add(where, "unknown source ids dropped", ids=bad, text=text)
    reason = None
    if not text:
        reason = "empty claim"
    elif not good:
        reason = "no valid source"
    elif _FORBIDDEN.search(text):
        reason = "position sizing / price target language"
    else:
        missing = [n.text for n in extract_numbers(text) if not number_found(n, ctx.numbers)]
        if missing:
            reason = f"number(s) not in the data: {', '.join(missing)}"
        else:
            reason, stated = insider_count_problem(text, ctx.insiders)
            good = _cite_all_insiders(good, stated, ctx)
        # What to watch and what would change the view are about the future, not a source.
        if not reason and not re.search(r"watch_next|next_check|change_view", where):
            fixed, reason = check_source_match(text, good, ctx)
            if not reason and fixed != good:
                res.add(where, "source corrected", was=good, now=fixed, text=text)
                good = fixed
    if reason:
        res.claims_removed += 1
        res.add(where, f"claim removed: {reason}", text=text)
        return None
    out = dict(claim)
    out[text_key] = text
    out["source_ids"] = good
    return out


def _check_prose(text: Any, ctx: Context, res: Result, where: str) -> str | None:
    if text is None:
        return None
    text = str(text).strip()
    if _FORBIDDEN.search(text):
        res.prose_flagged += 1
        res.add(where, "removed: position sizing / price target language", text=text)
        return "[removed by validator: position sizing or price target]"
    missing = [n.text for n in extract_numbers(text) if not number_found(n, ctx.numbers)]
    count_problem, _ = insider_count_problem(text, ctx.insiders)
    if count_problem:
        missing.append(count_problem)
    if missing:
        res.prose_flagged += 1
        res.add(where, "unverified number(s) in prose", numbers=missing, text=text)
        return f"{text} [unverified: {', '.join(missing)}]"
    return text


def _claims(items: Any, text_key: str, ctx: Context, res: Result, where: str) -> list[dict]:
    out = []
    for i, c in enumerate(items or []):
        if isinstance(c, str):
            c = {text_key: c, "source_ids": []}
        if not isinstance(c, dict):
            res.add(f"{where}[{i}]", "not an object; removed")
            continue
        cleaned = _check_claim(c, text_key, ctx, res, f"{where}[{i}]")
        if cleaned is not None:
            out.append(cleaned)
    return out


def _significance(claims: list[dict[str, Any]], res: Result, where: str) -> list[dict]:
    """Every reason gets a significance tag; most significant first."""
    for c in claims:
        sig = str(c.get("significance") or "").lower()
        if sig not in SIGNIFICANCE:
            res.add(where, f"significance not one of {SIGNIFICANCE}; set to moderate", value=sig)
            sig = "moderate"
        c["significance"] = sig
    return sorted(claims, key=lambda c: SIGNIFICANCE.index(c["significance"]))


def _change_view(rows: Any, ctx: Context, res: Result, where: str) -> list[dict[str, Any]]:
    """Rows of {evidence, current, changes_if, source_ids}: what would overturn the view."""
    out = []
    for i, r in enumerate((rows or [])[:MAX_CHANGE_VIEW_ROWS]):
        if not isinstance(r, dict) or not r.get("evidence") or not r.get("changes_if"):
            res.add(f"{where}[{i}]", "change_view row needs evidence and changes_if; removed")
            continue
        text = f"{r['evidence']}: {r.get('current') or ''}. {r['changes_if']}"
        cleaned = _check_claim(
            {"text": text, "source_ids": r.get("source_ids")}, "text", ctx, res, f"{where}[{i}]"
        )
        if cleaned is not None:
            out.append(
                {
                    "evidence": str(r["evidence"]).strip(),
                    "current": str(r.get("current") or "").strip(),
                    "changes_if": str(r["changes_if"]).strip(),
                    "source_ids": cleaned["source_ids"],
                }
            )
    return out


def _confidence_cap(ctx: Context) -> tuple[str, str] | None:
    """(highest allowed confidence, why) when the data is too old for full confidence."""
    f = ctx.freshness or {}
    fin = (f.get("financials") or {}).get("status")
    prices = (f.get("prices") or {}).get("status")
    if fin == "outdated":
        newer = f["financials"].get("newer_report")
        if newer:
            return "low", f"the {newer['form']} filed {newer['filed']} isn't in the numbers yet"
        return "low", f"financials are {f['financials'].get('age_days')} days old"
    if prices in ("behind", "missing"):
        return "medium", f"prices {prices}"
    if fin in ("stale", "missing"):
        return "medium", f"financials {fin}"
    return None


def independent_sources(claims: list[dict[str, Any]], ctx: Context) -> int:
    groups = {
        ctx.sources[i].get("group", i)
        for c in claims
        for i in c.get("source_ids", [])
        if i in ctx.sources
    }
    if any(g.startswith("form4:") for g in groups):  # the summary is the same Form 4s
        groups = {g for g in groups if not g.startswith("insiders:")}
    return len(groups)


def validate_specialist(
    report: dict[str, Any], ctx: Context, res: Result, where: str
) -> dict[str, Any]:
    out = copy.deepcopy(report)
    out["findings"] = _claims(report.get("findings"), "claim", ctx, res, f"{where}.findings")
    out["risks"] = _claims(report.get("risks"), "claim", ctx, res, f"{where}.risks")
    for key in ("confidence", "materiality"):
        for f in out["findings"]:
            if f.get(key) not in CONFIDENCE:
                res.add(where, f"finding {key} not one of {CONFIDENCE}", value=f.get(key))
    return out


# The decision desk compares and prioritizes; whether to buy or sell is Luka's call.
_TRADE = re.compile(
    r"^\W*(?:consider(?:ing)?\s+|start\s+)?(?:buy|sell|trim|add|reduce|exit)(?:ing|ming)?\b", re.I
)


def _next_check(raw: Any, ctx: Context, res: Result, where: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if _TRADE.search(str(raw.get("text") or "")):
        res.add(where, "removed: a trade instruction, not a check", text=raw.get("text"))
        return None
    cleaned = _claims([raw], "text", ctx, res, where)
    return cleaned[0] if cleaned else None


def _not_strengthening(
    evidence: list[dict[str, Any]], ctx: Context, rules: dict[str, Any]
) -> str | None:
    """Why a thesis can't be called strengthening. A price that rose is the result Luka hoped
    for, not new support for the reason; and the business must not be getting worse."""
    kinds = {ctx.sources[i].get("type") for c in evidence for i in c["source_ids"]}
    if kinds <= {"prices", "portfolio"}:
        return "the evidence is only the share price"
    limit = rules.get("strengthening_max_decline_pts")
    f = ctx.fundamentals or {}
    if limit is None:
        return None
    for key, name in (
        ("operating_margin_change_pts", "the operating margin"),
        ("growth_acceleration_pts", "sales growth"),
    ):
        if f.get(key) is not None and f[key] < -limit:
            return f"{name} is down {abs(f[key]):g} points"
    return None


_UNREAD = re.compile(
    r"\b(?:8-K|filings?)\b.*\b(?:not|isn't|wasn't|weren't|un)[ -]?"
    r"(?:\w+ )?(?:fetched|read|collected|available|summari[sz]ed)\b",
    re.I,
)
_NO_INSIDERS = re.compile(r"\b(?:insider|Form 4)\b", re.I)


def _missing_data(raw: Any, ctx: Context, res: Result, where: str) -> list[str]:
    """The agent's gaps, except those the packet can settle: which 8-Ks have no text, and
    whether insiders traded (no trades is an answer, not a gap)."""
    out = []
    for x in raw or []:
        line = str(x)
        if ctx.unread_filings is not None and _UNREAD.search(line):
            res.add(f"{where}.missing_data", "replaced by the packet's own list", text=line)
        elif ctx.insiders and _NO_INSIDERS.search(line):
            res.add(f"{where}.missing_data", "removed: insider trades were checked", text=line)
        else:
            out.append(line)
    if ctx.unread_filings:
        out.append(f"Text not collected for: {', '.join(ctx.unread_filings)}")
    return out


# How the agents' working terms read in the report. Luka never sees a "packet".
_PLAIN = [
    (re.compile(r"\s*\(?\bsource_ids?\b\s*[:=]\s*[\w:.-]+\)?", re.I), ""),
    (re.compile(r"\b(?:the|this)\s+(?:[\w-]+\s+){0,2}packets?\b", re.I), "the data"),
    (re.compile(r"\bpackets?\b", re.I), "data"),
    (re.compile(r"\bXBRL (?=figures|facts|data)", re.I), "SEC "),
    (re.compile(r",?\s*\bz(?:-score)?\s*(?:of\s*)?[=:]?\s*[-+−]\d+(?:\.\d+)?", re.I), ""),
]
# "Growth slowed from +16.4% to +11.7% (quarter-over-quarter)": both are yearly growth rates.
_FROM_TO = re.compile(r"\bfrom [-+−]?\d[\d.]*% to [-+−]?\d[\d.]*%", re.I)
_QOQ = re.compile(r"\b(?:quarter[- ](?:over|on)[- ]quarter|q/q|qoq)\b", re.I)


def plain_words(text: str) -> str:
    for pattern, new in _PLAIN:
        text = pattern.sub(new, text)
    if re.search(r"\bgrowth\b", text, re.I) and _FROM_TO.search(text):
        text = _QOQ.sub("yearly growth, latest quarter vs the one before", text)
    return text


def _plain(obj: Any) -> Any:
    """``plain_words`` on everything the report prints; ids, links and labels stay."""
    if isinstance(obj, str):
        return plain_words(obj)
    if isinstance(obj, list):
        return [_plain(x) for x in obj]
    if isinstance(obj, dict):
        keep = ("source_ids", "_sources", "data_freshness", "insiders", "thesis")
        return {k: v if k in keep else _plain(v) for k, v in obj.items()}
    return obj


def validate_item(
    item: dict[str, Any], ctx: Context, held: bool, rules: dict[str, Any], res: Result, where: str
) -> dict[str, Any]:
    out = copy.deepcopy(item)
    out["held"] = held
    for key in ("headline", "what_happened", "change_view_if", "check_next", "horizon"):
        out[key] = _check_prose(item.get(key), ctx, res, f"{where}.{key}")
    move = item.get("move")
    if isinstance(move, dict):
        cleaned_move = _claims([move], "text", ctx, res, f"{where}.move")
        out["move"] = cleaned_move[0] if cleaned_move else None
    else:
        out["move"] = None
        if move:
            res.add(f"{where}.move", "move must be {text, source_ids}; removed")
    out["watch_next"] = _claims(item.get("watch_next"), "text", ctx, res, f"{where}.watch_next")
    out["next_check"] = _next_check(item.get("next_check"), ctx, res, f"{where}.next_check")
    out["reasons"] = _significance(
        _claims(item.get("reasons"), "text", ctx, res, f"{where}.reasons"), res, f"{where}.reasons"
    )
    out["significance"] = out["reasons"][0]["significance"] if out["reasons"] else "low"
    out["change_view"] = _change_view(item.get("change_view"), ctx, res, f"{where}.change_view")
    out["bull"] = _claims(item.get("bull"), "text", ctx, res, f"{where}.bull")
    out["bear"] = _claims(item.get("bear"), "text", ctx, res, f"{where}.bear")
    trend = item.get("trend")
    if isinstance(trend, dict):
        cleaned = _claims([trend], "text", ctx, res, f"{where}.trend")
        out["trend"] = cleaned[0] if cleaned else None
    elif trend:
        out["trend"] = None
        res.add(f"{where}.trend", "trend must be {text, source_ids}; removed")

    tc = item.get("thesis_check")
    if held:
        if not isinstance(tc, dict):
            res.add(where, "holding without a thesis_check")
            out["thesis_check"] = None
        else:
            status = tc.get("status")
            if status not in THESIS_STATUS:
                res.add(f"{where}.thesis_check", "unknown status", value=status)
                status = None
            evidence = _claims(
                tc.get("evidence"), "text", ctx, res, f"{where}.thesis_check.evidence"
            )
            if status == "strengthening":
                why_not = _not_strengthening(evidence, ctx, rules)
                if why_not:
                    res.add(f"{where}.thesis_check", f"strengthening set to intact: {why_not}")
                    status = "intact"
            out["thesis_check"] = {
                "thesis": tc.get("thesis"),
                "status": status,
                "evidence": evidence,
            }
    else:
        out["thesis_check"] = None

    allowed = rules["held_stances"] if held else rules["watch_stances"]
    no_stance = rules.get("no_stance")  # absent in runs made before the vocabulary change
    stance = item.get("stance")
    if no_stance and stance == no_stance:
        stance = None
    conf = item.get("confidence")
    if conf not in CONFIDENCE:
        res.add(where, f"confidence not one of {CONFIDENCE}", value=conf)
        conf = "low"
    cap = _confidence_cap(ctx)
    if cap and CONFIDENCE.index(conf) > CONFIDENCE.index(cap[0]):
        res.add(where, f"confidence capped at {cap[0]}: {cap[1]}", value=conf)
        conf = cap[0]
        out["confidence_capped"] = cap[1]
    out["confidence"] = conf
    out["data_freshness"] = ctx.freshness
    out["insiders"] = {
        k: v
        for k, v in (ctx.insiders or {}).items()
        if k not in ("sellers_detail", "largest_recent", "note")
    }
    summary = ctx.sources.get(out["insiders"].get("source_id") or "")
    if summary:
        out["insiders"]["url"] = summary.get("url")
    if stance:
        why = None
        if stance not in allowed:
            why = f"'{stance}' is not allowed here (allowed: {', '.join(allowed)})"
        elif cap and cap[0] == "low":
            why = cap[1]
        elif CONFIDENCE.index(conf) < CONFIDENCE.index(rules["stance_min_confidence"]):
            why = f"confidence {conf} is below {rules['stance_min_confidence']}"
        else:
            n = independent_sources(out["reasons"], ctx)
            need = int(rules["stance_min_independent_sources"])
            if n < need:
                why = f"the reasons rest on {n} independent source(s), {need} needed"
        if why:
            res.stances_withheld += 1
            res.add(where, f"stance withheld: {why}", stance=stance)
            out["stance"] = no_stance
            out["stance_withheld_reason"] = f"Evidence below the bar: {why}."
        else:
            res.stances_given += 1
            out["stance"] = stance
    else:
        out["stance"] = no_stance
        if not out.get("stance_withheld_reason"):
            out["stance_withheld_reason"] = "No stance given."
    out["missing_data"] = _missing_data(item.get("missing_data"), ctx, res, where)
    out["disagreements"] = [d for d in item.get("disagreements") or [] if isinstance(d, dict)]
    return out


def _about(text: Any, everything: Context, contexts: dict[str, Context]) -> Context:
    """The shared context plus the insider totals of the one stock a line is about."""
    named = [s for s in contexts if re.search(rf"\b{re.escape(s)}\b", str(text or ""))]
    if len(named) != 1:
        return everything
    return Context({}, everything.numbers, insiders=contexts[named[0]].insiders)


def validate_run(run_dir: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Validate the specialists' reports and the final report of one run."""
    manifest = json.loads((run_dir / "index.json").read_text(encoding="utf-8"))
    rules = manifest["rules"]
    res = Result()
    contexts: dict[str, Context] = {}
    specialists: dict[str, dict[str, Any]] = {}
    for t in manifest["tickers"]:
        ctx = load_context(run_dir, t["packet"])
        contexts[t["symbol"]] = ctx
        for agent, rel in t["reports"].items():
            p = run_dir / rel
            if not p.exists():
                res.add(f"{agent}/{t['symbol']}", "report missing")
                continue
            try:
                report = json.loads(p.read_text(encoding="utf-8"))
            except ValueError as exc:
                res.add(f"{agent}/{t['symbol']}", f"report is not valid JSON: {exc}")
                continue
            specialists[f"{agent}/{t['symbol']}"] = validate_specialist(
                report, ctx, res, f"{agent}/{t['symbol']}"
            )

    final_path = run_dir / manifest["final_report"]
    final: dict[str, Any] | None = None
    if not final_path.exists():
        res.add("final", "final report missing")
    else:
        try:
            raw = json.loads(final_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raw = None
            res.add("final", f"final report is not valid JSON: {exc}")
        if raw is not None:
            # Prose across tickers may quote any packet or the portfolio summary.
            portfolio_nums: list[float] = []
            _collect_values(manifest.get("portfolio"), portfolio_nums)
            market = manifest.get("market") or {}
            market_nums: list[float] = []
            _collect_values({k: v for k, v in market.items() if k != "sources"}, market_nums)
            portfolio_nums += market_nums
            everything = Context(
                {}, [n for c in contexts.values() for n in c.numbers] + portfolio_nums
            )
            market_ctx = Context(market.get("sources") or {}, market_nums)
            held = {t["symbol"]: t["held"] for t in manifest["tickers"]}
            depth = {t["symbol"]: t["depth"] for t in manifest["tickers"]}
            final = {
                "run_date": manifest["run_date"],
                "data_as_of": manifest["data_as_of"],
                "summary": _check_prose(raw.get("summary"), everything, res, "final.summary"),
                "portfolio_note": _check_prose(
                    raw.get("portfolio_note"), everything, res, "final.portfolio_note"
                ),
                "brief": None,
                "market_context": None,
                "items": [],
            }
            brief = raw.get("brief")
            if isinstance(brief, dict):
                final["brief"] = {
                    k: _check_prose(
                        brief.get(k),
                        _about(brief.get(k), everything, contexts),
                        res,
                        f"final.brief.{k}",
                    )
                    for k in BRIEF_KEYS
                }
                if not final["summary"]:
                    final["summary"] = " ".join(v for v in final["brief"].values() if v)
            mc = raw.get("market_context")
            if isinstance(mc, dict):
                cleaned_mc = _claims([mc], "text", market_ctx, res, "final.market_context")
                if cleaned_mc:
                    final["market_context"] = cleaned_mc[0]
                    final["market_context"]["_sources"] = {
                        sid: market_ctx.sources[sid] for sid in cleaned_mc[0]["source_ids"]
                    }
            for i, item in enumerate(raw.get("items") or []):
                sym = str(item.get("ticker", "")).upper()
                if sym not in contexts:
                    res.add(f"final.items[{i}]", "ticker not in this run; removed", ticker=sym)
                    continue
                ctx = Context(
                    contexts[sym].sources,
                    contexts[sym].numbers + portfolio_nums,
                    contexts[sym].freshness,
                    contexts[sym].insiders,
                    contexts[sym].texts,
                    contexts[sym].names,
                    contexts[sym].fundamentals,
                    contexts[sym].unread_filings,
                )
                cleaned = validate_item(item, ctx, held[sym], rules, res, f"final.{sym}")
                cleaned["ticker"] = sym
                cleaned["depth"] = depth[sym]
                cleaned["_sources"] = {
                    sid: contexts[sym].sources[sid]
                    for c in (
                        ([cleaned["move"]] if cleaned.get("move") else [])
                        + cleaned["watch_next"]
                        + ([cleaned["next_check"]] if cleaned.get("next_check") else [])
                        + cleaned["reasons"]
                        + cleaned["bull"]
                        + cleaned["bear"]
                        + ([cleaned["trend"]] if cleaned.get("trend") else [])
                        + ((cleaned.get("thesis_check") or {}).get("evidence") or [])
                        + cleaned["change_view"]
                    )
                    for sid in c["source_ids"]
                }
                final["items"].append(cleaned)
            covered = {it["ticker"] for it in final["items"]}
            for sym, is_held in held.items():
                if is_held and sym not in covered:
                    res.add("final", "holding has no item (no thesis check)", ticker=sym)

    summary = res.summary()
    removed_share = (
        summary["claims_removed"] / summary["claims_total"] if summary["claims_total"] else 0.0
    )
    summary["claims_removed_share"] = round(removed_share, 3)
    summary["publishable"] = bool(final and final["items"])
    validation = {"summary": summary, "issues": res.issues}
    (run_dir / "validation.json").write_text(
        json.dumps(validation, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if final is not None:
        final = _plain(final)
        final["validation"] = summary
        final["specialists"] = specialists
        (run_dir / "reports" / "final.validated.json").write_text(
            json.dumps(final, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return final, validation
