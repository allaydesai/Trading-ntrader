"""``conversion_ticker``: a cross's USD conversion pair, by ticker (QA fix d)."""

import pytest

from src.services.fx.symbols import conversion_ticker, with_price_type, without_price_type

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("ticker", "expected"),
    [
        ("EURGBP", "GBPUSD"),
        ("eur/gbp", "GBPUSD"),
        ("EUR.GBP", "GBPUSD"),
        ("EURUSD", None),
        ("USDJPY", None),
        ("GBPUSD", None),
        ("AAPL", None),
    ],
)
def test_only_a_cross_needs_a_conversion_pair(ticker, expected):
    assert conversion_ticker(ticker) == expected


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("1-DAY-LAST", "1-DAY"),
        ("1-DAY-MID", "1-DAY"),
        ("1-hour-bid", "1-HOUR"),
        ("30-MINUTE-ASK", "30-MINUTE"),
        (" 5-minute ", "5-MINUTE"),
        ("1-DAY", "1-DAY"),
        ("1-DAY-FOO", "1-DAY-FOO"),
    ],
)
def test_without_price_type_drops_only_a_known_price_type(spec, expected):
    assert without_price_type(spec) == expected


def test_with_and_without_price_type_round_trip():
    assert with_price_type(without_price_type("1-DAY-MID"), "LAST") == "1-DAY-LAST"
    assert with_price_type("1-DAY-LAST", "MID") == "1-DAY-MID"
