"""Regression coverage for the KRX listing formats used to validate news."""

import pandas as pd
import pytest

from pipeline.market_intel import MarketIntelScanner


def _resolve(listings, *symbols):
    scanner = MarketIntelScanner.__new__(MarketIntelScanner)
    scanner._get_krx_listings = lambda: listings
    issue = {"affected_tickers": [
        {"name": name, "ticker": ticker, "direction": "up"} for name, ticker in symbols
    ]}
    scanner._validate_tickers([issue])
    assert all(t["direction"] == "up" for t in issue["affected_tickers"])
    return [t["ticker"] for t in issue["affected_tickers"]]


def test_krx_listing_code_wins_over_row_number_and_is_stable_after_reordering():
    df = pd.DataFrame({"Name": ["삼성전자", "SK하이닉스"], "Code": ["005930", "000660"]})
    symbols = [("삼성전자", "005930"), ("SK하이닉스", ""), ("", "5930")]
    for frame in (df, df.iloc[::-1].reset_index(drop=True), df.set_index("Code"),
                  df.set_index("Code").rename_axis(None)):
        assert _resolve(frame, *symbols) == ["005930", "000660", "005930"]


def test_exact_match_repairs_conflicting_ticker_without_guessing_between_names():
    df = pd.DataFrame({"Code": ["012345", "054321", "012346", "012347"],
                       "Name": ["가상전자", "가상전자우", "동일", "동일"]})
    assert _resolve(df, ("가상전자", "054321"), ("전자우", ""), ("가상", ""), ("동일", "")) == [
        "012345", "054321",
    ]


@pytest.mark.parametrize("frame", [
    None, pd.DataFrame(), pd.DataFrame({"Name": ["가상전자"]}),
    pd.DataFrame({"Name": ["가상전자"]}, index=pd.RangeIndex(1, 2, name="Code")),
    pd.DataFrame({"Name": ["가상전자"]}, index=[1234]),
])
def test_missing_code_column_never_converts_an_ordinal_into_a_symbol(frame):
    assert _resolve(frame, ("가상전자", ""), ("가상전자", "1234"), ("", "000000"), ("", "005930")) == ["005930"]


def test_only_supported_codes_reach_the_numeric_krx_price_tracker():
    df = pd.DataFrame({"Code": [5930.0, None, "ABC123", "000000", "bad", "1234567"],
                       "Name": ["가상전자", "미상", "알파벳", "영", None, "장문"]})
    assert _resolve(df, ("가상전자", ""), ("미상", ""), ("알파벳", "ABC123"),
                    ("영", ""), ("장문", "1234567")) == ["005930"]
