import pytest

from market_intel.collectors.filing_text import html_to_text, strip_cover
from market_intel.delivery.analysis import highlights, lead_sentences
from market_intel.signals.filing_class import classify

COVER = (
    "FORM 8-K\nNotes Due 2027\nKO27\nAny Issuer Notice should be delivered to the above "
    "offices with a copy to TSV.Notice@jpmchase.com.\n"
)
JPM = COVER + (
    "Item 8.01.\nOther Events.\nOn December 15, 2026, JPMorgan Chase & Co. closed a public "
    "offering of $3,000,000,000 aggregate principal amount of Fixed-to-Floating Rate "
    "Subordinated Notes due 2037.\nIn connection with this offering, the legal opinion as to "
    "the legality of the Notes is being filed as Exhibit 5.1.\nSIGNATURE\nManaging Director"
)
KO = COVER + (
    "Item\n5.02. Departure of Directors or Certain Officers; Election of Directors; "
    "Appointment of Certain Officers; Compensatory\nArrangements of Certain Officers.\n"
    "On December 9, 2026, the Board of Directors of\nThe Coca-Cola Company increased the size "
    "of the Board to 13 members and elected Howard G. Buffett as a Director\nof the Company, "
    "effective immediately. Mr. Buffett previously served on the Board from late 2010 to 2017.\n"
    "SIGNATURES\nExecutive Vice President"
)


def test_debt_offering_is_routine_and_quoted_without_the_cover():
    c = classify("8.01,9.01", JPM)
    assert (c.kind, c.label) == ("routine", "$3.0B debt offering")
    [quote] = lead_sentences(strip_cover(JPM))
    assert quote.startswith("On December 15, 2026, JPMorgan Chase & Co. closed a public offering")


def test_new_director_is_a_board_change_and_quoted_whole():
    assert classify("5.02,9.01", KO).kind == "board"
    [quote] = highlights(strip_cover(KO), "5.02")
    assert quote.startswith("On December 9, 2026, the Board of Directors of The Coca-Cola")
    assert quote.endswith(
        "elected Howard G. Buffett as a Director of the Company, effective immediately."
    )


@pytest.mark.parametrize(
    ("items", "body", "kind"),
    [
        (
            "5.02",
            "Jane Roe resigned as Chief Financial Officer and director.",
            "material",
        ),
        ("5.07", "The directors were elected at the annual meeting.", "routine"),
        ("8.01", "The Board declared a regular quarterly dividend of $0.51 per share.", "routine"),
        ("8.01", "The Board declared a quarterly dividend, an increase of 5%.", "material"),
        (
            "8.01",
            "It issued $2 billion of senior notes to finance the acquisition.",
            "material",
        ),
        ("8.01", "The company sold $1 billion of convertible senior notes due 2031.", "material"),
        ("8.01", "The FDA declined to approve the company's lead drug.", "material"),
        ("2.02,8.01", "Results. The company also sold senior notes due 2031.", "material"),
        ("1.01,2.03", "The company entered into a revolving credit agreement.", "routine"),
    ],
)
def test_classes(items, body, kind):
    assert classify(items, f"Item {items[:4]} Heading.\n{body}").kind == kind


def test_missing_text_is_never_called_routine():
    assert classify("8.01", "").kind == "material"


def test_html_source_line_breaks_do_not_split_sentences():
    assert html_to_text("<p>has been elected as a\ndirector</p><p>Next</p>") == (
        "has been elected as a director\nNext"
    )
    assert html_to_text("plain text\nfiling") == "plain text\nfiling"
