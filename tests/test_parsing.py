from datetime import date
from app.services.parsing import (cap, derive_citation_and_case_no, derive_court, extract_date_from_sub, parse_date,
                                  split_case_description, trailing_paren_date, year_from)


def test_parse_date_formats():
    assert parse_date("28 June 2017") == date(2017, 6, 28)
    assert parse_date("12th July, 2017") == date(2017, 7, 12)
    assert parse_date("3.9.2026") == date(2026, 9, 3)
    assert parse_date("OCTOBER 31, 2023") == date(2023, 10, 31)
    assert parse_date("—") is None and parse_date("31.02.2020") is None


def test_date_only_from_short_segments():
    sub = "Karnataka High Court · W.P. 123/2024 · 05 Mar 2025 · held that the notification dated 1 July 2017 is valid " + "x" * 80
    assert extract_date_from_sub(sub) == "05 Mar 2025"  # not the statute date buried in long holding text


def test_year_and_trailing_date():
    assert year_from("Circular No. 156/12/2021-GST") == 2021
    assert trailing_paren_date("Clarification on refunds (17th Nov, 2021)") == "17th Nov, 2021"


def test_court_line_and_description():
    assert derive_court("hc", "X vs Y", "Orissa High Court · Writ Petition")[1] == "High Court - Orissa (Writ Petition)"
    assert derive_court("sc", "X", "Civil Appeal No. 1/2020")[1] == "Supreme Court (Civil Appeal)"
    sub = "[2024] 10 S.C.R. 793 · Civil Appeal No. 2948/2023 · 2024 INSC 756 · 03 Oct 2024 · Upheld Section 17(5)(d)"
    assert split_case_description(sub) == "Upheld Section 17(5)(d)"
    cit, no = derive_citation_and_case_no(sub)
    assert "S.C.R." in cit and no.startswith("Civil Appeal")


def test_cap_never_exceeds_limit():
    assert len(cap("x" * 500, 160)) == 160 and cap(None, 10) == ""
