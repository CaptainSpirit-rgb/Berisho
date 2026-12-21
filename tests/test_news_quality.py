"""Headline rules, on real headlines from the 18 Dec 2026 digest that prompted them."""

import datetime as dt

import pytest

from market_intel import config
from market_intel.signals.news_quality import NewsRules, aliases, same_story

SEC = {s.symbol: s for s in config.load_watchlist()}
RULES = NewsRules(config.load_settings())
T0 = dt.datetime(2026, 12, 18, 12)


def rows(*items):
    return [
        {"headline": h, "source": s, "published_at": T0 - dt.timedelta(minutes=i)}
        for i, (s, h) in enumerate(items)
    ]


@pytest.mark.parametrize(
    ("symbol", "source", "headline"),
    [
        ("KO", "Yahoo Finance Video", "Who's making money off Avengers: Endgame?"),
        ("KO", "Reuters", "Who's making money off Avengers: Endgame?"),
        ("MSFT", "TIKR", "FERC Clears the Gas Pipeline for Oracle’s Project Jupiter."),
        ("JPM", "Reuters", "Nvidia Has Lost $2.8 Trillion in Value Since October."),
        ("NVDA", "Motley Fool", "Could Your Nvidia Investment Double by the End of 2027?"),
        ("MSFT", "Trefis", "MSFT Stock In 2027: Is A Rebound To $625 Realistic?"),
        ("AAPL", "24/7 Wall St.", "Forget Sandisk. Micron Has Apple in Its Corner."),
        ("NVDA", "Reuters", "Morning Bid: Is Nvidia off Santa's naughty list?"),
        # JPMorgan's analysts on other companies: not news about JPMorgan.
        ("JPM", "TIKR", "JPMorgan Just Upgraded Wells Fargo but Kept Its $92 Target."),
        ("JPM", "Investing.com", "J.P. Morgan turns cautious on Renk as technology shifts"),
        ("JPM", "Bloomberg", "JPMorgan Strategists See $140 Billion Stock Buying"),
        ("JPM", "Zacks", "Should JPMorgan Diversified Return ETF (JPUS) Be on Your Radar?"),
    ],
)
def test_noise_is_not_shown(symbol, source, headline):
    assert RULES.rank(rows((source, headline)), SEC[symbol], 3) == []


@pytest.mark.parametrize(
    ("symbol", "source", "headline"),
    [
        ("JPM", "Banking Dive", "DOJ blasts JPMorgan, other banks in debanking report"),
        ("AAPL", "The Wall Street Journal", "Apple Challenges EU’s $2 Billion Antitrust Fine"),
        ("KO", "Just Drinks", "CCEP lines up Coca-Cola bottling takeover in Denmark, Finland"),
        ("AAPL", "MT Newswires", "Apple Wins Appeal Against $502 Million Patent Fee"),
    ],
)
def test_company_news_is_shown_and_scored(symbol, source, headline):
    assert len(RULES.rank(rows((source, headline)), SEC[symbol], 3)) == 1
    assert RULES.counts_for_sentiment(headline, source, SEC[symbol])


def test_better_sources_first_and_one_headline_per_story():
    picked = RULES.rank(
        rows(
            ("Simply Wall St.", "JPMorgan Chase (JPM) Adds Paul Ryan To Board Risk Committee"),
            ("MT Newswires", "JPMorgan Aiming for Post-Quantum Encryption by July"),
            ("Reuters", "JPMorgan's Dimon says targeting post-quantum encryption by July"),
        ),
        SEC["JPM"],
        3,
    )
    assert [p["source"] for p in picked] == ["Reuters", "Simply Wall St."]


def test_passing_mention_is_not_the_subject():
    verdict = RULES.judge(
        "Qualcomm Is the Real Loser in Apple’s $8.5 Billion Micron Deal", "TIKR", SEC["AAPL"]
    )
    assert verdict.subject == "mention"


def test_driver_names_the_move_and_its_cause():
    news = rows(
        ("Motley Fool", "Nvidia stock soars after big news"),  # blocked source
        ("Investor's Business Daily", "Techs Fall On Micron Earnings After Nvidia Leads Surge"),
        ("Euronews", "Nvidia shares jump nearly 12% as Lutnick says CEO should not face charges"),
        ("Reuters", "Nvidia shares fall 3% after export ruling"),  # wrong direction
    )
    assert RULES.find_driver(news, SEC["NVDA"], 11.8)["source"] == "Euronews"
    assert RULES.find_driver(news, SEC["NVDA"], -4.0)["source"] == "Reuters"
    assert RULES.find_driver(news[:1], SEC["NVDA"], 11.8) is None


def test_peer_earnings_when_nothing_names_the_company():
    news = rows(
        ("Reuters", "Micron forecasts revenue above estimates on AI demand"),
        ("Reuters", "Broadcom opens a new office"),
    )
    assert "Micron" in RULES.find_peer_news(news, SEC["NVDA"])["headline"]
    assert RULES.find_peer_news(news[1:], SEC["NVDA"]) is None


def test_aliases_default_to_the_short_company_name():
    names = {
        "The Coca-Cola Company": "Coca-Cola",
        "JPMorgan Chase & Co.": "JPMorgan Chase",
        "NVIDIA Corporation": "NVIDIA",
    }
    for name, short in names.items():
        assert aliases(config.Security("X", name)) == (short,)
    assert not same_story("Apple sued in EU", "Apple opens store in Paris", SEC["AAPL"])
