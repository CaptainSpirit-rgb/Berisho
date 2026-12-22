"""Mistakes found in the report of 22 Dec 2026, rebuilt from its data: insider sales that
were option exercises, a count with too few sources, and a headline blended into a filing."""

import datetime as dt

import pytest

from market_intel.config import Security
from market_intel.delivery import report as report_render
from market_intel.research import packet, validate

SINCE = dt.date(2026, 9, 22)
# insider, day, plan, exercised, sold, price, shares held after
KO_TRADES = [
    ("000179", "Braun Henrique", "2026-11-27", True, 93887, 93887, 97.28, 100704),
    ("000177", "ARROYO MANUEL", "2026-11-17", False, 57581, 57581, 99.40, 99514),
    ("000175", "Douglas Monica Howard", "2026-11-16", False, 13005, 9064, 100.14, 21666),
    ("000173", "QUAN NANCY", "2026-11-12", False, 15000, 15000, 98.00, 223330),
    ("000171", "QUAN NANCY", "2026-11-05", False, 20585, 20585, 95.62, 223330),
    ("000169", "Perez Beatriz R", "2026-11-02", False, 67548, 67548, 94.91, 160428),
]


def insert(con, acc, line, name, day, code, shares, price, after, plan):
    con.execute(
        "INSERT INTO insider_transactions (accession_no, line_no, cik, symbol, insider_name, "
        "insider_title, transaction_date, transaction_code, acquired_disposed, shares, price, "
        "shares_after, plan_10b5_1, ownership) "
        "VALUES (?, ?, 21344, 'KO', ?, 'Executive Vice President', ?, ?, ?, ?, ?, ?, ?, 'D')",
        [acc, line, name, day, code, "A" if code == "M" else "D", shares, price, after, plan],
    )


@pytest.fixture
def ko(con):
    for n, name, day, plan, exercised, sold, price, after in KO_TRADES:
        acc = f"0000021344-26-{n}"
        insert(con, acc, 1, name, day, "M", exercised, 50.0, after + sold, plan)
        insert(con, acc, 2, name, day, "S", sold, price, after, plan)
    src = packet.Sources()
    ins = packet._insiders(con, "KO", SINCE, src, 21344)
    return ins, validate.Context(
        src.items,
        [13.7, 36.7],
        insiders=ins,
        texts={k: v["label"] for k, v in src.items.items()},
        names=frozenset({"ko", "coca", "cola"}),
    )


def form4(n):
    return f"form4:0000021344-26-{n}:2"


def test_option_exercises_are_not_a_smaller_stake(ko):
    ins, _ = ko
    assert (ins["sellers"], ins["sale_filings"]) == (5, 6)
    assert ins["sellers_by_10b5_1_plan"] == {"all": 1, "some": 0, "none": 4, "unknown": 0}
    assert ins["sellers_only_selling_exercised_options"] == 5
    assert {p["pct_of_direct_holdings_sold"] for p in ins["sellers_detail"]} == {0.0}
    assert "pct_of_direct_holdings_sold" not in ins["largest_recent"][0]
    assert ins["largest_recent"][0]["options_exercised_in_same_filing"] == 93887
    assert report_render.insider_line(ins) == (
        "5 sold $25.6M since 22 Sep (4 outside a 10b5-1 plan, all only sold shares from "
        "options just exercised); nobody bought"
    )


def test_partly_exercised_sale_counts_the_net_reduction(con):
    insert(con, "a", 1, "X", "2026-11-02", "M", 100, 50.0, 1100, False)
    insert(con, "a", 2, "X", "2026-11-02", "S", 300, 90.0, 800, False)
    p = packet._insiders(con, "KO", SINCE, packet.Sources())["sellers_detail"][0]
    assert p["pct_of_direct_holdings_sold"] == 20.0  # 1,000 shares before, 800 after
    assert p["sold_shares_from_option_exercises"] == "some"


def test_insider_count_cites_every_filing(ko):
    _, ctx = ko
    res = validate.Result()
    three_people = [form4("000177"), form4("000175"), form4("000173"), form4("000171")]
    claim = {
        "text": "Four of five insider sellers acted outside 10b5-1 plans.",
        "source_ids": three_people,
    }
    out = validate._check_claim(claim, "text", ctx, res, "final.KO.reasons[0]")
    assert out["source_ids"] == [*three_people, "insiders:KO"]
    assert validate.independent_sources([out], ctx) == 4  # the summary adds no new source
    cited = report_render._ReportOut(False).cite(out["source_ids"], ctx.sources)
    assert cited == " ([KO Form 4s])"


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("Four of five insider sellers acted outside 10b5-1 plans", True),
        ("Three of five insider sellers acted outside 10b5-1 plans", False),
        ("Four of six insiders sold shares", False),
        ("Four EVPs sold shares outside any 10b5-1 plan", True),
        ("Five EVPs sold shares outside any 10b5-1 plan", False),
        ("7 insiders sold in the window", False),
        ("Two directors joined the board", True),  # nothing to do with trades
    ],
)
def test_insider_counts_must_match_the_data(ko, text, ok):
    ins, _ = ko
    assert (validate.insider_count_problem(text, ins)[0] is None) is ok


# ------------------------------------------------------------------ claims and sources
NOTES = "filing:0001193125-26-497514"
DOJ, FED = "news:21dc311a56", "news:3a658681ae"


@pytest.fixture
def jpm():
    src = packet.Sources()
    src.add(NOTES, "filing", "JPM 8-K filed 2026-12-15", url="https://sec.gov/x", date="2026-12-15")
    src.add(DOJ, "headline", "Banking Dive: DOJ blasts JPMorgan, other banks in debanking report")
    src.add(
        FED, "headline", "MT Newswires: JPMorgan Avoids Higher Capital Surcharges Under Fed Cap"
    )
    src.add("prices:JPM", "prices", "JPM daily prices (Yahoo)")
    texts = {k: v["label"] for k, v in src.items.items()}
    texts[NOTES] += "\nJPMorgan Chase closed an offering of Subordinated Notes due 2037."
    return validate.Context(src.items, [], texts=texts, names=frozenset({"jpm", "jpmorgan"}))


def check(ctx, text, ids, where="final.JPM.reasons[1]"):
    res = validate.Result()
    out = validate._check_claim({"text": text, "source_ids": ids}, "text", ctx, res, where)
    return (out or {}).get("source_ids"), " | ".join(i["problem"] for i in res.issues)


def test_claim_blending_a_headline_into_a_filing_is_removed(jpm):
    ids, problems = check(
        jpm,
        "Fed held capital surcharges flat; DOJ debanking report criticised JPM in Dec 15 8-K "
        "context.",
        [FED, NOTES],
    )
    assert ids is None
    assert "doesn't mention DOJ" in problems and "Banking Dive" in problems


def test_wrong_citation_is_corrected(jpm):
    ids, problems = check(jpm, "A DOJ report criticised the bank over debanking.", [NOTES])
    assert ids == [DOJ] and "source corrected" in problems


def test_right_citations_are_left_alone(jpm):
    assert check(jpm, "The 8-K covers Subordinated Notes due 2037.", [NOTES]) == ([NOTES], "")
    assert check(jpm, "The DOJ criticised big banks.", [DOJ]) == ([DOJ], "")
    # A filing whose text wasn't collected might say it, so nothing is claimed about it.
    del jpm.texts[NOTES]
    assert check(jpm, "The 8-K mentions the DOJ report.", [NOTES]) == ([NOTES], "")


def test_headline_repeats_a_filing_only_on_the_same_topic(tmp_path):
    (tmp_path / "n.txt").write_text("JPMorgan Chase closed a public offering of notes due 2037")
    filing = {
        "source_id": NOTES,
        "items": "8.01 other events",
        "documents": [{"text_file": "n.txt"}],
    }
    sec = Security("JPM", "JPMorgan Chase", 19617)

    def same(headline, f=filing):
        return packet._same_topic(headline, f["source_id"], [f], tmp_path, sec)

    assert same("JPMorgan prices public offering of notes")
    assert not same("DOJ blasts JPMorgan, other banks in debanking report")
    results = {**filing, "items": "2.02 results of operations"}
    assert same("JPMorgan beats estimates as trading surges", results)


# ----------------------------------------------------------------------------- layout
@pytest.mark.parametrize(
    ("source", "name"),
    [
        (
            {
                "type": "financials",
                "label": "KO SEC financials (XBRL), period ending 2026-10-02, from 10-Q filed "
                "2026-10-28",
            },
            "KO 10-Q",
        ),
        ({"type": "filing", "label": "JPM 8-K filed 2026-12-15"}, "JPM 8-K, 15 Dec"),
        ({"type": "headline", "label": "Reuters: Lutnick says CEO Jensen Huang..."}, "Reuters"),
        ({"type": "prices", "label": "KO daily prices (Yahoo)"}, None),
    ],
)
def test_source_names_are_short_and_whole(source, name):
    assert report_render.source_name("id", source) == name


def test_two_documents_never_share_a_link_name():
    out = report_render._ReportOut(False)
    assert out.link("Reuters", "https://a") == "[Reuters]"
    assert out.link("Reuters", "https://b") == "[Reuters 2]"
    assert out.link("Reuters", "https://a") == "[Reuters]"
    assert out.refs == {"Reuters": "https://a", "Reuters 2": "https://b"}


def test_brief_tells_the_same_story_once():
    final = {
        "items": [{"ticker": "KO"}, {"ticker": "JPM"}],
        "brief": {
            "changed": "JPM rose.",
            "matters": "KO's operating margin is compressing.",
            "attention": "KO's margin compression merits attention.",
        },
    }

    def brief():
        out = report_render._ReportOut(False)
        report_render._brief(out, final)
        return out.text()

    assert "What matters, and needs your attention:** KO's operating margin" in brief()
    assert "merits attention" not in brief()
    final["brief"]["attention"] = "Nothing needs action today."
    assert "**Needs your attention:** Nothing needs action today." in brief()


# ------------------------------------------------------------------- stale financials
def test_bank_revenue_uses_the_net_of_interest_tag(con):
    """JPM's 2026 10-Qs report RevenuesNetOfInterestExpense; its 10-Ks used Revenues."""
    from market_intel import screener
    from market_intel.screener import facts
    from market_intel.screener.metrics import company_metrics

    screener.init_schema(con)

    def item(start, end, val, form, filed):
        accn = f"{form}-{filed}"
        return dict(start=start, end=end, val=val, accn=accn, form=form, filed=filed)

    year = item("2025-01-01", "2025-12-31", 180e9, "10-K", "2026-02-13")
    net = [
        item("2026-07-01", "2026-09-30", 50.172e9, "10-Q", "2026-11-03"),
        item("2026-01-01", "2026-09-30", 157.355e9, "10-Q", "2026-11-03"),
        item("2026-01-01", "2026-06-30", 107.183e9, "10-Q", "2026-08-06"),
        item("2026-01-01", "2026-03-31", 53e9, "10-Q", "2026-05-01"),
        item("2025-07-01", "2025-09-30", 46e9, "10-Q", "2026-11-03"),
        item("2025-01-01", "2025-09-30", 135e9, "10-Q", "2026-11-03"),
    ]
    tags = {"Revenues": [year], "RevenuesNetOfInterestExpense": net}
    doc = {"cik": 19617, "facts": {"us-gaap": {t: {"units": {"USD": v}} for t, v in tags.items()}}}
    facts.upsert_facts(con, facts.parse_companyfacts(doc))
    m = company_metrics(con, dt.date(2026, 12, 21), [19617])[19617]
    assert m["period_end"] == dt.date(2026, 9, 30) and m["data_age_days"] == 82
    assert m["revenue_ttm"] == pytest.approx(157.355e9 + 45e9)  # nine months plus Q4 2025
    assert m["quarter_growth"] == pytest.approx(50.172 / 46 - 1)


def test_financials_are_fetched_again_after_a_new_report(con, monkeypatch):
    from market_intel import screener
    from market_intel.screener import facts

    monkeypatch.setattr(facts, "CONCEPTS_CHANGED", dt.datetime(2000, 1, 1))
    screener.init_schema(con)
    con.execute(
        "INSERT INTO xbrl_facts (cik, metric, concept, period_end, duration_days, value, "
        "accession_no, filed_date) VALUES (1045810, 'revenue', 'Revenues', '2026-07-26', 91, "
        "1.0, 'a1', '2026-08-28')"
    )

    def file_report(acc, form, filed):
        con.execute(
            "INSERT INTO filings (accession_no, cik, symbol, form_type, filed_date) "
            "VALUES (?, 1045810, 'NVDA', ?, ?)",
            [acc, form, filed],
        )

    class Client:
        calls = 0

        def get_json(self, url):
            self.calls += 1
            item = {
                "start": "2026-07-27",
                "end": "2026-10-25",
                "val": 2.0,
                "accn": "a2",
                "form": "10-Q",
                "filed": "2026-12-09",
            }
            return {
                "cik": 1045810,
                "facts": {"us-gaap": {"Revenues": {"units": {"USD": [item]}}}},
            }

    client, nvda = Client(), [Security("NVDA", "NVIDIA", 1045810)]
    file_report("a1", "10-Q", "2026-08-28")
    file_report("a9", "8-K", "2026-12-15")
    assert packet.refresh_fundamentals(con, nvda, client) == []  # nothing newer
    file_report("a2", "10-Q", "2026-12-09")
    assert packet.refresh_fundamentals(con, nvda, client) == ["NVDA"]
    assert packet.refresh_fundamentals(con, nvda, client) == [] and client.calls == 1
    # Stored before the app read more tags: fetched again.
    monkeypatch.setattr(facts, "CONCEPTS_CHANGED", dt.datetime(2100, 1, 1))
    assert packet.refresh_fundamentals(con, nvda, client) == ["NVDA"]
